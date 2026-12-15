"""Interactive CLI with persistent sessions: python -m analyst.cli --session <id>."""

import argparse
import asyncio
import logging

from analyst.errors import ServiceError
from analyst.runtime import Runtime


async def chat(runtime: Runtime, session_id: str | None) -> None:
    session = (runtime.store.get_session(session_id) if session_id
               else runtime.store.create_session())
    print(f"Session: {session.id}\nAsk a question (Ctrl+C to quit).\n")
    try:
        while True:
            try:
                question = input("you> ").strip()
            except (KeyboardInterrupt, EOFError):
                break
            if not question:
                continue
            run = await runtime.run_analysis(session.id, question)
            print(f"\nRun: {run.id} [{run.status}]")
            if run.answer:
                a = run.answer
                value = a.value if a.value is not None else (
                    "Analysis complete" if a.execution_ids or a.artifact_ids else "No answer"
                )
                print(f"{value}\n{a.explanation}\n\nSQL:\n{a.sql}\n")
                for artifact in run.artifacts:
                    if artifact.id in a.artifact_ids:
                        _, path = runtime.artifacts.get(session.id, artifact.id)
                        print(f"{artifact.kind}: {artifact.filename}\n  {path}\n  ID: {artifact.id}")
            else:
                print(f"Analysis stopped: {run.error_code}\n")
    finally:
        await runtime.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", help="Resume an existing local conversation")
    parser.add_argument("--list-sessions", action="store_true")
    parser.add_argument("--verbose", action="store_true", help="Print safe JSON run events")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(message)s")
    try:
        runtime = Runtime()
        if args.list_sessions:
            for session in runtime.store.list_sessions():
                print(f"{session.id}  {session.title}  {session.updated_at}")
        else:
            asyncio.run(chat(runtime, args.session))
    except ServiceError as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
