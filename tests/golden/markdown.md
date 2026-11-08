### modeldrift: DRIFT ALERT

- model: `gpt-x "quoted" \ back`
- endpoint: `http://127.0.0.1:11434/v1`
- probe set: `0123456789ab`
- drift index: 50.00 (1 of 2 comparable probes changed)
- 95% interval: 9.4-90.5 (Wilson)

| probe | verdict | detail |
| --- | --- | --- |
| `math-1` | CHANGED | `exact output differs; CONFIRMED` |
| `fact-1` | UNCHANGED | `ok` |
| `fact-2` | UNSTABLE | `no consensus` |
| `json-1` | UNCONFIRMED | `did not replicate` |
| `evil\u202e-1` | ERROR | `boom \x1b[31m red \| pipe 'tick' @user` |

`by surface (changed/comparable): evil\u202e 0/0 (+1 excluded), fact 0/1 (+1 excluded), json 0/0 (+1 excluded), math 1/1`
