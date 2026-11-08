## modeldrift: fake-model

- Endpoint: `ENDPOINT`
- Probe set: `9d548916fb51`
- Drift index: **9.09** (1 of 11 probes changed)
- Probes: 1 changed, 10 unchanged, 0 errored, 0 unstable, 11 total
- **DRIFT ALERT**: index exceeds threshold 0.0

### CHANGED

| Probe | Detail |
|---|---|
| math-1 | exact output differs |

#### math-1

```diff
--- baseline
+++ current
@@ -1 +1 @@
-42
+43
```
