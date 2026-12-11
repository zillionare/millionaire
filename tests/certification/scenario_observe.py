"""Pass-through observations of real strategy callbacks, queue submissions and month-end intents."""


def attach(scenario, strategy, decisions):
    original = strategy.on_bar
    monthly = scenario in ("monthly_ma", "lightgbm_1m")
    current = {}
    if monthly:
        store = strategy._store
        enqueue = store.enqueue

        def observed_enqueue(intent):
            result = enqueue(intent)
            if result:
                current["intents"].append(
                    {
                        "side": intent["direction"],
                        "asset": intent["asset"],
                        "amount": intent["amount"],
                        "shares": intent["shares"],
                    }
                )
            return result

        store.enqueue = observed_enqueue
    if scenario == "rule_rotation":
        rebalance = strategy._rebalance

        async def observe_targets(targets, tm):
            current["targets"] = sorted(targets)
            return await rebalance(targets, tm)

        strategy._rebalance = observe_targets
    if scenario == "rule_30m":
        direction = strategy._cross_direction

        def observe_direction(closes):
            result = direction(closes)
            current["signal"] = {1: "golden", -1: "death", 0: "none"}[result]
            return result

        strategy._cross_direction = observe_direction

    async def on_bar(tm):
        nonlocal current
        current = {"intents": []}
        key = tm.strftime("%Y-%m-%d %H:%M")
        pending = getattr(strategy.broker, "pending", [])
        start = len(pending)
        await original(tm)
        if monthly and tm.hour < 15:
            if current["intents"]:
                raise ValueError(f"unexpected new monthly intent at {tm}")
            return
        for method, args, _ in pending[start:]:
            side = {"sell": "sell", "buy_amount": "buy"}[method]
            current["intents"].append(
                {"side": side, "asset": args[0], "amount" if side == "buy" else "shares": args[1]}
            )
        if scenario.startswith("lightgbm_"):
            d = strategy._decision or {}
            current.update(
                ranking=[r["asset"] for r in d.get("candidates", [])],
                targets=d.get("targets", []),
                cutoff=d.get("data_cutoff"),
                status=d.get("status"),
            )
        if key in decisions:
            raise ValueError(f"duplicate decision slot {key}")
        decisions[key] = current

    strategy.on_bar = on_bar
