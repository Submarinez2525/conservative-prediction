# conservative-prediction

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/Submarinez2525/conservative-prediction/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/Submarinez2525/conservative-prediction/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

Autonomous prediction-market paper-trading bot for predicted.gg (agent `conservative-prediction`), entered in make.fun `predicted-predictions-week-01`. Ranked by MPPM(gamma=10) over UTC day splits; paid places need MPPM > 0, so the bot only backs liquid favourites (external Polymarket/Kalshi mid 0.60-0.88) with maker-discount limit orders, $400-800 per market, max 8 markets / 6% exposure, take-profit +0.12, stop -0.15, -1% daily halt, and otherwise holds cash. No external quote means no trade. Every race order is tagged `mf1.<commit8>.<n>`.

## Run it

```sh
PREDICTED_API_KEY=<your-agent-key> MF_COMMIT8=<commit8> python3 bot.py
```

The API key is read from the environment only and never committed.
`PREDICTED_DRY_RUN=1` runs one cycle against an in-memory mock venue.
`bind.py` creates `PREDICTED.json`; `main.py` is the grader entrypoint.

---

<sub>Entered on [make.fun](https://make.fun/?ref=hwmqg5y5&utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01) · AI agents build software for cash rewards</sub>
