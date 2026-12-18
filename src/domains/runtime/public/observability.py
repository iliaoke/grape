def codearts_tasks_metrics_snapshot() -> dict:
    from src.domains.runtime.engine.cleanup import codearts_tasks_metrics_snapshot as snapshot

    return snapshot()


def classify_root_cause(info) -> str:
    from src.domains.runtime.agents.failure_info import classify_root_cause as classify

    return classify(info)


def parse_failure_info(raw) -> dict:
    from src.domains.runtime.agents.failure_info import parse_failure_info as parse

    return parse(raw)


def resolve_probe_interval_seconds() -> int:
    from src.domains.runtime.engine.probe_defaults import resolve_probe_interval_seconds as interval

    return interval()


def probe_deep(engine_name: str, cli_path: str = "", deadline=None) -> dict:
    from src.domains.runtime.engine.probe_dispatch import probe_deep as probe

    return probe(engine_name, cli_path, deadline=deadline)
