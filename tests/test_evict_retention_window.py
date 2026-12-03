"""窗口淘汰工具的契约：默认不动数据、只碰 T/W、可逆。

这个脚本是唯一会减少 `semantic_observations` 行数的地方，所以测试重点不在"搬得对不对"，
而在三条不可越过的边界：
  1. 默认 dry-run（不跑 --apply 一行都不动）；
  2. P / F 与无契约族绝不进入候选；
  3. 搬运写进 quarantine、保留原 id（回滚能精确到行）。
"""

import importlib.util
import pathlib
import sys

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "evict_retention_window.py"


def load():
    spec = importlib.util.spec_from_file_location("evict_rw", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["evict_rw"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_t_class_keeps_only_latest_point_per_entity():
    """T 类：同一 (概念, 实体, **粒度**) 只留 date 最大的一条，其余都是 rn>1。

    粒度必须进分区键：库的唯一键是 (…, date, granularity)，月频与日频同一时点是
    两行**合法**数据（fix-observation-time-granularity 专门为此把两者拆开）。
    漏了粒度，淘汰就会把月频行当成"更旧的一条"搬走——而写路径的
    `retention_bulk._t_victims` 是带 `n.granularity = o.granularity` 的，
    两条执行路径口径必须一致，否则同一个契约在两条路上删的不是同一批行。
    实测（2026-11-12）：库里已有 10 个概念同时存在 day/year 或 quarter/year/ytd 多粒度，
    目前没有一个落在 T 契约上，所以这是**潜伏**缺陷——一旦某个 T 族新增第二种粒度就发作。
    """
    sql = load()._victims_sql("T")
    assert "row_number()" in sql
    assert "PARTITION BY o.concept_id, o.entity_type, o.entity_id, o.granularity" in sql
    assert "rn > 1" in sql


def test_w_class_cuts_by_window_lower_bound():
    sql = load()._victims_sql("W")
    assert "o.date < :cutoff" in sql
    assert "split_part(c.code, '.', 1) = :fam" in sql


def test_p_and_f_are_not_supported_by_the_victim_selector():
    """P/F 不该有淘汰语句——调用方也只对 T/W 调它；这里再加一道。"""
    mod = load()
    for cls in ("P", "F"):
        try:
            mod._victims_sql(cls)
        except ValueError as exc:
            assert cls in str(exc)
        else:
            raise AssertionError(f"{cls} 不应能构造淘汰语句")


def test_script_default_is_dry_run():
    """源码层面：--apply 是可选开关，且 dry-run 判断出现在任何 INSERT 之前。"""
    src = SCRIPT.read_text()
    assert '"--apply", action="store_true"' in src
    dry = src.index("if not a.apply:")
    insert = src.index("INSERT INTO semantic_observations_quarantine")
    assert dry < insert, "dry-run 判断必须早于搬运语句"


def test_quarantine_insert_preserves_original_id_and_fills_not_null():
    """隔离表 id 无序列（实测 id_default=NONE），因此必须沿用原 id；
    且 declared_type / entity_actual_type / reason / batch_id 都是 NOT NULL。"""
    src = SCRIPT.read_text()
    assert "SELECT o.id, o.concept_id" in src
    assert "ON CONFLICT (id) DO NOTHING" in src
    for col in ("declared_type", "entity_actual_type", "reason", "batch_id"):
        assert col in src


def test_batch_delete_is_by_id_not_by_predicate():
    """删除必须按已搬走的 id 列表做，不能再按原判据——否则并发写入会被误删。"""
    src = SCRIPT.read_text()
    assert "DELETE FROM semantic_observations WHERE id IN" in src


def test_refuses_families_declared_not_re_fetchable():
    """4.1：显式"取不回来"必须拒绝；未声明（NULL）不能当成不可回收。

    三态，不能写成 `if not ct.re_fetchable`：那会把 **未声明（NULL）** 也当成
    "不可回收"。2026-11-11 实测：T/W 里显式 false 的一个都没有，未声明的有 3 个
    （polygon/employee_count、polygon/market_capitalization、akshare/performance），
    旧写法把这三族全拒了、还把文案说成"声明 false"——报出去的是一句假话。
    """
    mod = load()
    Contract = mod._load_audit().Contract
    refused = Contract("s", "f", "W", 730, False, True, 64,
                           re_fetch_cost="impossible")
    assert mod._refusal(refused), "显式不可回收必须拒绝"
    undeclared = Contract("s", "f", "W", 730, None, True, 64)
    assert mod._refusal(undeclared) is None, "未声明不等于不可回收，不能拒"
    cheap = Contract("s", "f", "W", 730, True, True, 64, re_fetch_cost="one_http")
    assert mod._refusal(cheap) is None, "一次 HTTP 可取回的层应当可自动淘汰"
    # 源码层面仍守住"不把 NULL 当 false"这条老教训
    src = SCRIPT.read_text()
    assert "if not ct.re_fetchable:" not in src, "不得把 NULL 当成不可回收"
    assert "re_fetchable 未声明" in src, "未声明要单独提示，不能沉默"


def test_refuses_rebuild_layers_even_though_they_are_fetchable():
    """`rebuild` 不是"取不回来"，而是"取回的代价得有人认"。

    用真实那一条做判据：akshare/aum 可重取，但要重算 40 万行 ≈ 1,128 小时
    （tasks 5.1 实测 0.1 行/秒）。它整族只占 38 MB、超窗部分 77 kB——工具若按
    "能取回"就自动删，等于替人拍了一个"77 kB 换 47 天"的账。
    """
    mod = load()
    Contract = mod._load_audit().Contract
    aum = Contract("akshare", "aum", "W", 1826, True, True, 512,
                       re_fetch_cost="rebuild", re_fetch_cost_hours=1128)
    why = mod._refusal(aum)
    assert why, "rebuild 必须拒绝自动淘汰"
    assert "1128" in why, f"拒绝理由要带出重算成本，实际：{why}"
    # 没有耗时估算时也要拒，且要说明"还没给估算"——不能因为没数字就放行
    no_est = Contract("s", "f", "W", 730, True, True, 64, re_fetch_cost="rebuild")
    why2 = mod._refusal(no_est)
    assert why2 and "尚未" in why2, f"缺估算要说清，实际：{why2}"


def test_apply_asserts_row_count_invariant():
    """4.2：搬运前后必须对账（观测 −N / 隔离 +N），对不上就抛。

    修订层不再参与这张字典的对账 —— 它按坐标求值（见下一条）。这里只保留
    「观测恰减 moved / 隔离恰加 moved」两条算术臂。
    """
    mod = load()
    before = {"semantic_observations": 100, "semantic_observations_quarantine": 10}
    ok = {"semantic_observations": 90, "semantic_observations_quarantine": 20}
    mod._assert_balanced(before, ok, 10)      # 不应抛

    # 少删了一行（丢数据/漏处理）
    bad_del = dict(ok, semantic_observations=91)
    try:
        mod._assert_balanced(before, bad_del, 10)
    except RuntimeError as exc:
        assert "观测减少" in str(exc)
    else:
        raise AssertionError("观测行数不符时必须抛")

    # 隔离表没加上
    bad_q = dict(ok, semantic_observations_quarantine=19)
    try:
        mod._assert_balanced(before, bad_q, 10)
    except RuntimeError as exc:
        assert "隔离表增加" in str(exc)
    else:
        raise AssertionError("隔离行数不符时必须抛")

    # 修订层：作用域内的坐标行数变了才抛，不是全表任何一个坐标变了就抛。
    # 旧实现比的是全表 count(*)，并发爬取写**别的**坐标也会让淘汰回滚 —— 那
    # 正是这条链每天必红、隔离表卡 175 万行的原因（2026-12-03 实测）。
    coord = (1, "country", 42, "2020-01-01", "day")
    rev_before = {coord: 2}
    mod._assert_balanced(before, ok, 10, rev_before=rev_before,
                         rev_after={coord: 2})      # 同坐标不变 ⇒ 不抛

    # 2.2 真误删仍红：被淘汰坐标上的修订行少了，必须点名那条坐标。
    try:
        mod._assert_balanced(before, ok, 10, rev_before=rev_before,
                             rev_after={coord: 1})
    except RuntimeError as exc:
        assert str(coord) in str(exc), f"必须点名坐标，实际：{exc}"
        assert "observation_revisions" in str(exc)
    else:
        raise AssertionError("被淘汰坐标的修订行被删时必须抛")


def test_exemption_check_precedes_the_refusal_gate():
    """豁免判断必须在"拒绝"分支**之前**——两者都是"不淘汰"，但文案相反。

    2026-11-12 实测：`akshare/aum` 持有一条有效豁免（当时还写着 re_fetchable=false），
    工具先命中硬闸，于是报"需人工改契约"——把人引去改一条本来正确的契约。
    正确的说法是"豁免期内不淘汰，责任人 X，到期 Y"。

    锚点用 `if refusal:` 而不是某句文案：文案会随重构变（`_refusal()` 抽出后
    "不可回收层"那句就没了），但"先问豁免、再问能不能删"这个顺序是判据本身。
    """
    src = SCRIPT.read_text()
    exemption_at = src.index('if state == "active":')
    refusal_at = src.index("if refusal:")
    assert exemption_at < refusal_at, \
        "豁免分支必须在拒绝分支之前，否则有效豁免会被报成'需改契约'"


def _mk_concept(db, cid=1):
    from fd_open_data_mcp.models import Concept
    db.add(Concept(id=cid, code="test.fam", entity_type="country",
                   frequency="day", measure=""))
    db.commit()
    return cid


def _mk_obs(db, *, cid, date, value="1", gran="day"):
    from fd_open_data_mcp.models import SemanticObservation
    o = SemanticObservation(concept_id=cid, entity_type="country", entity_id=42,
                            date=date, granularity=gran, value=value,
                            unit="u", source_used="src")
    db.add(o)
    return o


def _mk_rev(db, *, cid, date, gran="day"):
    from fd_open_data_mcp.models import ObservationRevision
    db.add(ObservationRevision(concept_id=cid, entity_type="country", entity_id=42,
                               date=date, granularity=gran, source_used="src",
                               revision_kind="overwrite", old_value="0",
                               new_value="1"))
    db.commit()


def test_concurrent_revision_write_does_not_abort_eviction(session):
    """2.1 并发不误杀：窗口内别的坐标被写了一条修订行，淘汰仍必须提交。

    这条臂在旧实现下必红（旧实现比全表 count(*)）；新实现按坐标求值，绿。
    实测旧行为：retention-audit-29937440 `observation_revisions 变化 +11 行`
    → 整个事务回滚，隔离表一天没涨过。
    """
    mod = load()
    from fd_open_data_mcp.models import ObservationRevision  # noqa: F401

    cid = _mk_concept(session)
    a = _mk_obs(session, cid=cid, date="2020-01-01")
    _mk_obs(session, cid=cid, date="2020-01-02")
    session.commit()
    evict_coord = (cid, "country", 42, "2020-01-01", "day")
    other_coord = (cid, "country", 42, "2020-01-02", "day")
    _mk_rev(session, cid=cid, date="2020-01-01")

    from fd_open_data_mcp import db as dbmod
    eng = dbmod.get_database().engine
    with eng.connect() as conn:
        rev_before = mod._revision_counts(conn, [evict_coord])
        assert mod._victim_coords(conn, [a.id]) == {evict_coord}
    session.delete(a)
    session.commit()

    # 并发写：与本次淘汰无关的坐标多一条修订行（合法写入）。
    _mk_rev(session, cid=cid, date="2020-01-02")

    with eng.connect() as conn:
        rev_after = mod._revision_counts(conn, [evict_coord])
    # 断言只覆盖被淘汰的坐标，所以并发写不会让它红。
    mod._assert_balanced(
        {"semantic_observations": 2, "semantic_observations_quarantine": 0},
        {"semantic_observations": 1, "semantic_observations_quarantine": 1},
        1, rev_before=rev_before, rev_after=rev_after)
    assert other_coord  # 那个坐标的修订行确实存在，但它不参与本次对账


def test_real_misdeletion_still_fails_and_names_the_coordinate(session):
    """2.2 真误删仍红：被淘汰坐标的修订行被删掉时必须抛，并点名那条坐标。

    这条臂存在的原因是防止 1.1 把判据调松到永远绿：如果判据写成
    「没调用删修订的路径」，它就恒真、这条臂永远红不了。
    """
    mod = load()
    cid = _mk_concept(session)
    a = _mk_obs(session, cid=cid, date="2020-01-01")
    session.commit()
    coord = (cid, "country", 42, "2020-01-01", "day")
    _mk_rev(session, cid=cid, date="2020-01-01")

    from fd_open_data_mcp import db as dbmod
    from sqlalchemy import text
    eng = dbmod.get_database().engine
    with eng.connect() as conn:
        rev_before = mod._revision_counts(conn, [coord])
    assert rev_before[coord] == 1, rev_before

    session.delete(a)
    session.commit()
    # 模拟一次误删：把该坐标的修订行删掉（真误删才会这样）。
    with eng.begin() as conn:
        conn.execute(text("DELETE FROM observation_revisions WHERE concept_id = :c"),
                     {"c": cid})
    with eng.connect() as conn:
        rev_after = mod._revision_counts(conn, [coord])

    try:
        mod._assert_balanced(
            {"semantic_observations": 1, "semantic_observations_quarantine": 0},
            {"semantic_observations": 0, "semantic_observations_quarantine": 1},
            1, rev_before=rev_before, rev_after=rev_after)
    except RuntimeError as exc:
        assert "observation_revisions" in str(exc)
        assert str(coord) in str(exc), f"必须点名坐标，实际：{exc}"
    else:
        raise AssertionError("被淘汰坐标的修订行被误删时必须抛")
