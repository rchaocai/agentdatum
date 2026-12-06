"""The CLI form: three commands, two of them the product.

`agentdatum ask` is the terminal door the book has used all along, now
behind the same assembly a request through the service reaches — same
profiles file, same governance policy, same router. `agentdatum serve`
starts the HTTP form. One personality in two shapes is the claim this
chapter makes; the CLI keeping it honest is the cheapest test of it.

The third command is an operator decision, recorded here: `agentdatum
bench` runs a public benchmark (BIRD dev) and nothing else. It is not
a capability door — every mechanism stays inspectable on the service
— it is the one place where a run's headline number is someone else's
caliber, and a capability CLI and a benchmark harness want different
defaults, different flags and different failure behavior.
"""

from __future__ import annotations

import argparse
import os
import sys

from agentdatum.evalpack import EvalDataError
from agentdatum.server import Principal, Rig, ServerConfig, config_from_env


def _principal_from_env(config: ServerConfig) -> Principal:
    """The CLI's caller is the operator at the terminal.

    There is no token to verify here, so the identity is the config's
    declared operator persona — named explicitly rather than inherited
    silently, because an audit row that says `operator` is a fact the
    operator agreed to by running the command."""
    keys = dict(config.api_keys)
    if keys:
        _, (actor, subject) = next(iter(keys.items()))
        return Principal(actor, subject, "cli")
    return Principal("operator", "admin", "cli")


def _ask(args: argparse.Namespace) -> int:
    config = config_from_env()
    rig = Rig(config)
    principal = _principal_from_env(config)
    rig.check_subject(principal)
    decision = rig.router.classify(args.question)
    model = rig.tiers.build(decision.tier)
    assembly = rig.assemble(args.profile, model, principal)
    session_id = args.session
    if session_id and rig.sessions.path(session_id).is_file():
        run = assembly.agent.followup(session_id, args.question)
    else:
        run = assembly.agent.answer(args.question, session_id=session_id or None)
        session_id = run.session_id
    rig.record_run_index(
        session_id, profile=args.profile, tier=decision.tier, actor=principal.actor
    )
    print(f"session: {session_id}")
    print(f"route:   {decision.task_class} -> {decision.tier} by {decision.rule}")
    print(f"stopped: {run.stopped}")
    if run.final:
        print(f"answer:  {run.final}")
    return 0 if run.stopped == "answered" else 1


def _serve(args: argparse.Namespace) -> int:
    import os

    import uvicorn

    # The workers re-import the app from the import string below, so the
    # command-line decisions cross the exec boundary as environment —
    # the one channel every worker reads identically.
    os.environ.setdefault("AGENTDATUM_MCP", args.mcp)
    os.environ.setdefault("AGENTDATUM_GROUNDING", args.grounding)
    if args.plan:
        os.environ["AGENTDATUM_PLAN"] = args.plan
    if args.governance:
        os.environ["AGENTDATUM_GOVERNANCE"] = args.governance
    if args.oidc_issuer:
        os.environ["AGENTDATUM_OIDC_ISSUER"] = args.oidc_issuer
    if args.oidc_audience:
        os.environ["AGENTDATUM_OIDC_AUDIENCE"] = args.oidc_audience
    uvicorn.run(
        "agentdatum.server:build_app_from_env",
        host=args.host,
        port=args.port,
        workers=args.workers,
        timeout_graceful_shutdown=10,
    )
    return 0


def _bench_model_factory():
    """The live model behind both arms and the judge. Resolving through
    the local config file (model.bird.local.json under the bench
    profile) keeps a benchmark run from silently borrowing the
    interactive gateway's model."""
    from agentdatum.model import AnthropicAgentModel, load_local_config

    cfg = load_local_config()
    if not cfg.get("model"):
        profile = os.environ.get("AGENTDATUM_MODEL_PROFILE", "")
        stem = f"model.{profile}.local.json" if profile else "model.local.json"
        raise EvalDataError(
            f"模型配置缺 model 字段：复制 model.local.example.json 为 {stem} 并填写"
        )
    from agentdatum.budget import configured_turn_output_cap

    return AnthropicAgentModel(
        str(cfg["model"]),
        max_tokens=configured_turn_output_cap(cfg),
        config=cfg,
    )


def _bench(args: argparse.Namespace) -> int:
    try:
        return _bench_run(args)
    except (EvalDataError, OSError) as exc:
        print(f"bench: {exc}", file=sys.stderr)
        return 1


def _bench_run(args: argparse.Namespace) -> int:
    """BIRD dev, official execution accuracy, two arms, the judge as a
    diagnostic. Resumable by default: a restarted run skips every
    (question, repeat) pair it already graded."""
    from pathlib import Path

    from agentdatum.bench import (
        ARMS,
        BirdBench,
        load_bird_dev,
        make_smoke,
        select_tasks,
    )
    from agentdatum.budget import Budget, budget_for_context

    data_root = Path(args.data)
    tasks = load_bird_dev(data_root / "dev.json")

    if args.make_smoke is not None:
        picked = make_smoke(tasks, n=args.make_smoke, out_path=Path(args.select))
        print(f"烟雾清单已写入 {args.select}（{len(picked)} 题）")
        return 0

    os.environ.setdefault("AGENTDATUM_MODEL_PROFILE", args.profile)
    selection = None if args.select == "dev" else Path(args.select)
    chosen = select_tasks(tasks, selection)
    if args.limit is not None:
        chosen = chosen[: args.limit]
    model_factory = _bench_model_factory
    model_factory()  # fail fast on a broken config, not at question one
    bench = BirdBench(
        chosen,
        data_root=data_root,
        out_root=Path(args.out),
        model_factory=model_factory,
        arms=ARMS if args.arm == "both" else (args.arm,),
        budget=budget_for_context(args.budget, Budget()),
        repeats=args.repeats,
        query_timeout_s=args.timeout,
        fresh=args.fresh,
        judge_factory=model_factory if args.judge else None,
        judge_model_name=os.environ.get("AGENTDATUM_MODEL_PROFILE", "bird"),
    )
    report = bench.run()
    print(report.render())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentdatum")
    sub = parser.add_subparsers(dest="command", required=True)

    ask = sub.add_parser("ask", help="answer one question in the terminal")
    ask.add_argument("question")
    ask.add_argument("--profile", default="analyst")
    ask.add_argument("--session", default=None)
    ask.set_defaults(func=_ask)

    serve = sub.add_parser("serve", help="start the HTTP service")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8600)
    serve.add_argument("--workers", type=int, default=1)
    serve.add_argument("--oidc-issuer", default="")
    serve.add_argument("--oidc-audience", default="")
    serve.add_argument(
        "--mcp", choices=["none", "inprocess", "discovery"], default="none"
    )
    serve.add_argument(
        "--governance",
        default="",
        help="none=完全不装配治理面（无审批/脱敏/拒绝，便于试用）；"
        "否则为策略文件路径，默认 ch26.governance.yaml",
    )
    serve.add_argument(
        "--grounding",
        choices=["on", "none"],
        default="on",
        help="none=关闭答案数字溯源检查（结果表仍返回），便于本地试用",
    )
    serve.add_argument(
        "--plan",
        choices=["on", "none"],
        default="",
        help="none=关闭多步骤规划（模型判定 + 计划执行），默认开启",
    )
    serve.set_defaults(func=_serve)

    bench = sub.add_parser("bench", help="公开基准：BIRD dev 执行准确率（两组对照）")
    bench.add_argument("--data", default="var/bird", help="dev.json 所在目录")
    bench.add_argument(
        "--select",
        default="fixtures/bird/smoke.jsonl",
        help="选题清单 JSONL；'dev' 表示全量 1,534 题",
    )
    bench.add_argument("--out", default="var/bench/bird")
    bench.add_argument("--limit", type=int, default=None, help="只跑前 N 题")
    bench.add_argument("--repeats", type=int, default=1)
    bench.add_argument("--arm", choices=["raw", "semantic", "both"], default="both")
    bench.add_argument("--budget", choices=["100k", "300k", "600k"], default="100k")
    bench.add_argument("--timeout", type=float, default=30.0, help="查询超时秒数")
    bench.add_argument(
        "--judge",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="对判错题追加 LLM judge 诊断（--no-judge 关闭）",
    )
    bench.add_argument(
        "--make-smoke",
        type=int,
        nargs="?",
        const=100,
        default=None,
        metavar="N",
        help="生成分层烟雾清单并退出（默认 100 题）",
    )
    bench.add_argument(
        "--fresh", action="store_true", help="清空输出目录后重跑（默认断点续跑）"
    )
    bench.add_argument(
        "--profile",
        default="bird",
        help="模型配置 profile，读 model.<profile>.local.json；"
        "置空字符串则回落 model.local.json",
    )
    bench.set_defaults(func=_bench)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
