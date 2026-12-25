# Clean Pump.fun 6H — Survivor Press

[![make.fun bounty](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![rank](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/ellenhuang-makefun/cleanpump-dec24-survivor-press/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![reward](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/ellenhuang-makefun/cleanpump-dec24-survivor-press/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)

Competition: [Clean Pump.fun 6H Paper Trading Benchmark (Dec 24)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)

Deterministic paper-trading bot for the make.fun pump.fun 6-hour replay
(10 SOL paper capital, no real funds). It buys the launch crowd, not the
launch: a coin must show distinct buyers, buy flow dominating sell flow,
no creator dump and no single wallet posing as the crowd, all in its first
minutes. The scout is cap-sized (1% of real reserve), then stake presses
only into positions already winning, harvests the whole leg at 2.2x, and
re-enters proven runners for another leg. Losers are cut at -15% and
stalls are left; there is no flow-turn exit, because in local replay that
exit killed the runners that pay for everything.

`main.py` is the entrypoint; `vendor/makefun_bot.py` is the kit's Python
SDK shim. Standard library only, no network, no clock, no randomness.
