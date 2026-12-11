"""CLI: `python -m pipeline run "<idea>"`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from pipeline import config
from pipeline.graph import Pipeline, PipelineOptions
from pipeline.state import PipelineState

EXIT_CODES = {
    "completed": 0,
    "halted_needs_user": 2,
    "failed": 1,
    "failed_max_dev_attempts": 1,
    "failed_deployment": 1,
    "failed_live_validation": 1,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pipeline",
        description="Turn a raw idea into a tested, deployed, validated, documented app.",
    )
    sub = parser.add_subparsers(dest="command")
    run = sub.add_parser("run", help="run the seven-agent pipeline")
    run.add_argument("idea", nargs="?", default="", help="the raw product idea")
    run.add_argument("--idea-file", help="read the idea from a text file instead")
    run.add_argument("--out", default="runs/latest", help="output directory (default: runs/latest)")
    run.add_argument("--llm", choices=["mock", "openai"], help="model backend (default: PIPELINE_LLM or mock)")
    run.add_argument("--model", help="model name for the openai backend")
    run.add_argument("--deploy-mode", choices=["local", "command"], help="deployment strategy")
    run.add_argument("--max-attempts", type=int, help="retry cap per stage (default: MAX_ATTEMPTS or 3)")
    run.add_argument("--port", type=int, help="fixed port for a local deployment")
    run.add_argument("--test-command", help="override the QA command")
    run.add_argument("--blueprint", help="offline scaffold name (see pipeline/blueprints/) instead of the demo template")
    run.add_argument("--interactive", action="store_true", help="pause for approval after analysis and before deploy")
    run.add_argument("--keep-server", action="store_true", help="leave the local deployment running when done")
    run.add_argument("--json", action="store_true", help="print the documented shared-state contract as JSON")
    return parser


def _interactive_approval(stage: str, state: PipelineState) -> bool:
    print(f"\n=== human approval required: {stage} ===")
    print(state.summary())
    if stage == "pre_deployment":
        print(f"target environment: local process; QA verdict: {state.test_scenarios_and_results.get('qa_verdict')}")
    try:
        answer = input("Approve and continue? [y/N] ").strip().lower()
    except EOFError:
        print("\nno stdin available for approval - rejecting")
        return False
    return answer in {"y", "yes"}


def _read_idea(args: argparse.Namespace) -> str:
    if args.idea_file:
        return Path(args.idea_file).read_text(encoding="utf-8").strip()
    return args.idea.strip()


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    known = {"run", "help", "-h", "--help"}
    if raw and raw[0] not in known:
        raw.insert(0, "run")
    if not raw:
        raw = ["run", "--help"]

    parser = build_parser()
    args = parser.parse_args(raw)
    if args.command is None:
        parser.print_help()
        return 2

    idea = _read_idea(args)
    if not idea:
        print("error: provide an idea (positional argument or --idea-file)", file=sys.stderr)
        return 2

    settings = config.Settings()
    if getattr(args, "model", None):
        settings.model = args.model

    options = PipelineOptions(
        out_dir=args.out,
        deploy_mode=args.deploy_mode,
        max_attempts=args.max_attempts or settings.max_attempts,
        port=args.port,
        test_command=args.test_command,
        blueprint=args.blueprint,
        auto_approve=not args.interactive,
        keep_server=args.keep_server,
    )

    def on_event(agent: str, message: str) -> None:
        print(f"[{agent}] {message}", flush=True)

    pipeline = Pipeline(
        llm=None,
        options=options,
        settings=settings,
        approval=_interactive_approval if args.interactive else None,
        on_event=on_event,
    )

    try:
        state = pipeline.run(idea)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ninterrupted - partial state remains in the output directory", file=sys.stderr)
        return 130

    print("\n=== pipeline result ===")
    print(f"status           : {state.status}")
    print(f"project          : {state.feasibility_report.get('project_name', '-')}")
    print(f"qa verdict       : {state.test_scenarios_and_results.get('qa_verdict', '-')}")
    print(f"live validation  : {state.live_validation_report.get('validation_status', '-')}")
    print(f"live url         : {state.deployment_metadata.get('live_url', '-') or '-'}")
    print(f"docs             : {', '.join(item['filename'] for item in state.documentation_artifacts) or '-'}")
    print(f"state            : {Path(args.out).resolve() / 'state.json'}")

    if args.json:
        print(json.dumps(state.contract(), indent=2))

    return EXIT_CODES.get(state.status, 1)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
