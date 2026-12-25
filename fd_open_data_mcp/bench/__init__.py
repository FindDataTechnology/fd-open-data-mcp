"""知验台（bench）数据域：ruler → verdict（ai-native-substrate W2）。

- `verdict.py`：尺子（`rulers.yaml`）+ 判定（`evaluate_dataset`）+ 本地追加账本 +
  `QueryEnvelope.trust` 块；
- `client.py`：bench machine 面（`/api/v1/distribution/{domain}/verdicts`，
  `X-Consumer-Token`）上报。

判定的落地不依赖上游在线：本地 JSONL 账本先落（`<layers_root>/verdicts.jsonl`），
配了 `FD_BENCH_URL` / `FD_BENCH_DOMAIN` / `FD_BENCH_CONSUMER_TOKEN` 才再上报知验台。
"""