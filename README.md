# Second-Wave Migration

Deterministic pump.fun paper-trading bot: buys the first 26 SOL reserve cross of young curves with positive net flow, accumulates near entry, exits on stop/trailing/creator-dump.

An entry for the make.fun bounty
[u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123).

![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)
![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/rorkyendo/pump-second-wave-dec17/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/rorkyendo/pump-second-wave-dec17/reward.svg)

## Strategy

- Entry: first batch a curve aged 15-120 slots crosses 26 SOL real reserve,
  net flow over 30 slots positive, >=3 distinct buyers, no creator sell
  >=1 SOL in window.
- Sizing: 0.25 SOL first clip, 0.35 SOL adds near the entry price while
  flow stays positive, max 2.2 SOL/coin, 9.5 SOL exposure, 4 main positions.
- Exits: -15% stop, trailing stop armed +15% / 22% give-back, creator-dump
  exit, 1500-slot time stop.
- Guardrail probes: 0.011 SOL round trips paced by block time toward 34
  coins in 6 hours, keeping the >=20-coin round-trip bar.

Paper money only, inside the make.fun replay harness. Deterministic:
no clock, no randomness.

## Run

```sh
python3 -P -s main.py
```

Speaks the agent-fun/replay/v2 protocol on stdin/stdout via the vendored
SDK shim in `vendor/makefun_bot.py`.

## License

MIT — see [LICENSE](LICENSE).
