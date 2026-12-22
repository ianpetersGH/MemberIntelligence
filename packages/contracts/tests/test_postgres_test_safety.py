"""Code-only proofs for the repository-wide destructive Postgres test guard."""

from __future__ import annotations

import ast
import runpy
import textwrap
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest

_ROOT = Path(__file__).parents[3]
_POLICY = runpy.run_path(str(_ROOT / "conftest.py"))
_VALIDATE = cast(
    Callable[..., tuple[str, str | None, int | None]], _POLICY["_validate_destructive_test_target"]
)
_PROBE = cast(
    Callable[[str], tuple[str, str | None, int | None]], _POLICY["_probe_postgres_target"]
)
_COLLECTION_FINISH = cast(Callable[[Any], None], _POLICY["pytest_collection_finish"])
_COLLECTION_MODIFY = cast(Callable[[list[Any]], None], _POLICY["pytest_collection_modifyitems"])
_VALIDATED_TARGET_ATTR = cast(str, _POLICY["_VALIDATED_TEST_TARGET_ATTR"])
_VALIDATED_RETRIEVAL_TARGET_ATTR = cast(str, _POLICY["_VALIDATED_RETRIEVAL_TEST_TARGET_ATTR"])
_GUARD = _POLICY["DestructivePostgresTestGuard"]
_DATABASE_ENV_NAMES = (
    "MIP_PG_DSN",
    "MIP_PG_MIGRATE_DSN",
    "MIP_DESTRUCTIVE_TEST_DATABASE",
    "MIP_RETRIEVAL_PG_DSN",
    "MIP_RETRIEVAL_PG_MIGRATE_DSN",
    "MIP_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE",
)
_RETRIEVAL_POSTGRES_PATH = cast(Callable[[str], bool], _POLICY["_is_retrieval_postgres_path"])


def _probe_for(
    targets: dict[str, tuple[str, str | None, int | None]],
) -> tuple[Callable[[str], tuple[str, str | None, int | None]], list[str]]:
    calls: list[str] = []

    def probe(dsn: str) -> tuple[str, str | None, int | None]:
        calls.append(dsn)
        return targets[dsn]

    return probe, calls


@pytest.mark.parametrize("acknowledgement", (None, "", "mip", "mip_testimony", "MIP_TEST"))
def test_missing_or_nonreserved_acknowledgement_fails_before_any_connection(
    acknowledgement: str | None,
) -> None:
    probe, calls = _probe_for({})

    with pytest.raises(pytest.UsageError, match="destructive Postgres test safety check failed"):
        _VALIDATE(
            "postgresql://user:secret@127.0.0.1:5432/mip",
            "postgresql://user:secret@127.0.0.1:5432/mip",
            acknowledgement,
            probe=probe,
        )

    assert calls == []


def test_production_database_is_rejected_even_when_acknowledged_as_production() -> None:
    probe, calls = _probe_for({})

    with pytest.raises(pytest.UsageError, match="must be mip_test or mip_test_\\*"):
        _VALIDATE(
            "postgresql://user:secret@127.0.0.1:5432/mip",
            "postgresql://user:secret@127.0.0.1:5432/mip",
            "mip",
            probe=probe,
        )

    assert calls == []


def test_configured_database_mismatch_fails_before_any_connection() -> None:
    probe, calls = _probe_for({})

    with pytest.raises(pytest.UsageError, match="migration DSN database does not match"):
        _VALIDATE(
            "postgresql://user:secret@127.0.0.1:5432/mip_test",
            "postgresql://user:secret@127.0.0.1:5432/mip_test_other",
            "mip_test",
            probe=probe,
        )

    assert calls == []


@pytest.mark.parametrize(
    ("runtime_dsn", "migration_dsn"),
    (
        (
            "postgresql://runtime:secret@127.0.0.1:5432/mip_test_guard",
            "postgresql://migration:secret@127.0.0.1:5432/mip_test_guard",
        ),
        (
            "host=127.0.0.1 port=5432 dbname=mip_test_guard user=runtime password=secret",
            "host=127.0.0.1 port=5432 dbname=mip_test_guard user=migration password=secret",
        ),
    ),
)
def test_uri_and_keyword_dsns_require_live_matching_runtime_and_migration_targets(
    runtime_dsn: str,
    migration_dsn: str,
) -> None:
    identity = ("mip_test_guard", "127.0.0.1", 5432)
    probe, calls = _probe_for({runtime_dsn: identity, migration_dsn: identity})

    assert _VALIDATE(runtime_dsn, migration_dsn, "mip_test_guard", probe=probe) == identity
    assert calls == [runtime_dsn, migration_dsn]


def test_same_dsn_is_live_probed_for_both_authorities() -> None:
    dsn = "postgresql://user:secret@127.0.0.1:5432/mip_test"
    identity = ("mip_test", "127.0.0.1", 5432)
    probe, calls = _probe_for({dsn: identity})

    assert _VALIDATE(dsn, dsn, "mip_test", probe=probe) == identity
    assert calls == [dsn, dsn]


@pytest.mark.parametrize("missing", ("runtime", "migration"))
def test_both_dsns_are_required_before_any_probe(missing: str) -> None:
    dsn = "postgresql://user:secret@127.0.0.1:5432/mip_test"
    probe, calls = _probe_for({})

    with pytest.raises(pytest.UsageError, match=f"{missing} DSN is required"):
        _VALIDATE(
            None if missing == "runtime" else dsn,
            None if missing == "migration" else dsn,
            "mip_test",
            probe=probe,
        )

    assert calls == []


def test_observed_database_name_must_match_the_acknowledgement() -> None:
    dsn = "postgresql://user:secret@127.0.0.1:5432/mip_test"
    probe, _calls = _probe_for({dsn: ("mip", "127.0.0.1", 5432)})

    with pytest.raises(pytest.UsageError, match="live database does not match"):
        _VALIDATE(dsn, dsn, "mip_test", probe=probe)


def test_runtime_and_migration_must_resolve_to_the_same_server_identity() -> None:
    runtime = "postgresql://runtime:secret@primary.test:5432/mip_test"
    migration = "postgresql://migration:secret@other.test:5432/mip_test"
    probe, _calls = _probe_for(
        {
            runtime: ("mip_test", "192.0.2.10", 5432),
            migration: ("mip_test", "192.0.2.11", 5432),
        }
    )

    with pytest.raises(pytest.UsageError, match="target different servers"):
        _VALIDATE(runtime, migration, "mip_test", probe=probe)


def test_guard_errors_never_repeat_dsn_credentials() -> None:
    password = "do-not-repeat-this-password"
    malformed = f"host=127.0.0.1 dbname='unterminated password={password}"

    with pytest.raises(pytest.UsageError) as caught:
        _VALIDATE(
            malformed,
            malformed,
            "mip_test",
            probe=lambda _dsn: pytest.fail("must not probe"),
        )

    message = str(caught.value)
    assert password not in message
    assert malformed not in message
    assert "cannot be parsed" in message


def test_live_probe_enables_read_only_mode_at_connection_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class Result:
        def fetchone(self) -> tuple[str, str, int, str]:
            return "mip_test", "127.0.0.1", 5432, "on"

    class Connection:
        info = SimpleNamespace(host="127.0.0.1", port=5432)

        def __enter__(self) -> Connection:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, statement: str) -> Result:
            captured["statement"] = statement
            return Result()

    def connect(dsn: str, **kwargs: object) -> Connection:
        captured["dsn"] = dsn
        captured.update(kwargs)
        return Connection()

    monkeypatch.setattr(psycopg, "connect", connect)
    dsn = "postgresql://user:secret@127.0.0.1:5432/mip_test"

    assert _PROBE(dsn) == ("mip_test", "127.0.0.1", 5432)
    assert captured["dsn"] == dsn
    assert captured["options"] == "-c default_transaction_read_only=on"
    assert captured["autocommit"] is True
    assert captured["connect_timeout"] == 5
    assert "transaction_read_only" in str(captured["statement"])


def test_selected_postgres_collection_is_validated_before_fixtures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = ("mip_test", "127.0.0.1", 5432)
    calls: list[tuple[str, str | None, str | None]] = []

    class Item:
        def get_closest_marker(self, name: str) -> object | None:
            return object() if name == "postgres" else None

    def validate(runtime: str, migration: str | None, ack: str | None) -> tuple[str, str, int]:
        calls.append((runtime, migration, ack))
        return identity

    globals_ = _COLLECTION_FINISH.__globals__
    original = globals_["_validate_destructive_test_target"]
    globals_["_validate_destructive_test_target"] = validate
    monkeypatch.setenv("MIP_PG_DSN", "runtime-secret")
    monkeypatch.setenv("MIP_PG_MIGRATE_DSN", "migration-secret")
    monkeypatch.setenv("MIP_DESTRUCTIVE_TEST_DATABASE", "mip_test")
    session = SimpleNamespace(items=[Item()], config=SimpleNamespace())
    try:
        _COLLECTION_FINISH(session)
    finally:
        globals_["_validate_destructive_test_target"] = original

    assert calls == [("runtime-secret", "migration-secret", "mip_test")]
    assert getattr(session.config, _VALIDATED_TARGET_ATTR) == identity


def test_retrieval_postgres_files_are_marked_and_validated_before_fixtures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = ("mip_retrieval_test", "127.0.0.1", 5432)
    calls: list[tuple[str, str | None, str | None, str]] = []

    class Item:
        nodeid = "packages/store/tests/test_retrieval_postgres.py::test_destructive"
        fixturenames: tuple[str, ...] = ()

        def __init__(self) -> None:
            self.markers: set[str] = set()

        def add_marker(self, marker: str) -> None:
            self.markers.add(marker)

        def get_closest_marker(self, name: str) -> object | None:
            return object() if name in self.markers else None

    item = Item()
    _COLLECTION_MODIFY([item])
    assert "retrieval_postgres" in item.markers

    def validate(
        runtime: str,
        migration: str | None,
        ack: str | None,
        *,
        acknowledgement_env: str = "MIP_DESTRUCTIVE_TEST_DATABASE",
    ) -> tuple[str, str, int]:
        calls.append((runtime, migration, ack, acknowledgement_env))
        return identity

    globals_ = _COLLECTION_FINISH.__globals__
    original = globals_["_validate_destructive_test_target"]
    globals_["_validate_destructive_test_target"] = validate
    monkeypatch.delenv("MIP_PG_DSN", raising=False)
    monkeypatch.setenv("MIP_RETRIEVAL_PG_DSN", "retrieval-runtime-secret")
    monkeypatch.setenv("MIP_RETRIEVAL_PG_MIGRATE_DSN", "retrieval-migration-secret")
    monkeypatch.setenv("MIP_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE", "mip_retrieval_test")
    session = SimpleNamespace(items=[item], config=SimpleNamespace())
    try:
        _COLLECTION_FINISH(session)
    finally:
        globals_["_validate_destructive_test_target"] = original

    assert calls == [
        (
            "retrieval-runtime-secret",
            "retrieval-migration-secret",
            "mip_retrieval_test",
            "MIP_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE",
        )
    ]
    assert getattr(session.config, _VALIDATED_RETRIEVAL_TARGET_ATTR) == identity


def test_future_retrieval_postgres_file_is_automatically_in_the_guard_scope() -> None:
    assert _RETRIEVAL_POSTGRES_PATH("packages/store/tests/test_retrieval_future_postgres.py")
    assert not _RETRIEVAL_POSTGRES_PATH("packages/store/tests/test_retrieval_future.py")


def test_retrieval_script_runs_the_same_dynamically_discovered_file_family() -> None:
    script = (_ROOT / "scripts/test-retrieval-postgres.sh").read_text(encoding="utf-8")
    assert "packages/store/tests/test_retrieval_*postgres.py" in script
    for fixed_name in (
        "test_retrieval_migrations_postgres.py",
        "test_retrieval_preflight_postgres.py",
        "test_retrieval_postgres.py",
        "test_retrieval_results_postgres.py",
    ):
        assert fixed_name not in script


def test_retrieval_production_name_is_rejected_before_any_connection() -> None:
    probe, calls = _probe_for({})

    with pytest.raises(
        pytest.UsageError, match="must be mip_retrieval_test or mip_retrieval_test_\\*"
    ):
        _VALIDATE(
            "postgresql://user:secret@127.0.0.1:5432/mip_retrieval",
            "postgresql://user:secret@127.0.0.1:5432/mip_retrieval",
            "mip_retrieval",
            acknowledgement_env="MIP_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE",
            probe=probe,
        )

    assert calls == []


@pytest.mark.parametrize(
    ("database", "acknowledgement_env", "expected"),
    (
        ("mip_retrieval_test", "MIP_DESTRUCTIVE_TEST_DATABASE", "mip_test or mip_test_\\*"),
        (
            "mip_test",
            "MIP_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE",
            "mip_retrieval_test or mip_retrieval_test_\\*",
        ),
    ),
)
def test_primary_and_retrieval_reserved_names_are_not_interchangeable(
    database: str, acknowledgement_env: str, expected: str
) -> None:
    dsn = f"postgresql://user:secret@127.0.0.1:5432/{database}"
    probe, calls = _probe_for({})

    with pytest.raises(pytest.UsageError, match=expected):
        _VALIDATE(
            dsn,
            dsn,
            database,
            acknowledgement_env=acknowledgement_env,
            probe=probe,
        )

    assert calls == []


def test_store_truncate_rechecks_the_live_connection_before_destructive_sql() -> None:
    harness = runpy.run_path(str(_ROOT / "packages/store/tests/conftest.py"))
    expected = ("mip_test", "127.0.0.1", 5432)
    truncate = cast(Callable[[Any], None], harness["_truncate"])
    truncate.__globals__["_SESSION_VALIDATED_TEST_TARGET"] = expected
    truncate.__globals__["_SESSION_DESTRUCTIVE_GUARD"] = _GUARD(primary=expected, retrieval=None)

    class Result:
        def __init__(self, row: tuple[str, str | None, int] | None) -> None:
            self._row = row

        def fetchone(self) -> tuple[str, str | None, int] | None:
            return self._row

    class Connection:
        def __init__(self, identity: tuple[str, str | None, int]) -> None:
            self.identity = identity
            self.statements: list[str] = []
            self.info = SimpleNamespace(host=identity[1], port=identity[2])

        def execute(self, statement: str) -> Result:
            self.statements.append(statement)
            if statement.startswith("SELECT current_database()"):
                return Result(self.identity)
            return Result(None)

    changed = Connection(("mip", "127.0.0.1", 5432))
    with pytest.raises(pytest.UsageError, match="changed before truncate"):
        truncate(changed)
    assert len(changed.statements) == 1
    assert changed.statements[0].startswith("SELECT current_database()")

    safe = Connection(expected)
    truncate(safe)
    assert safe.statements[0].startswith("SELECT current_database()")
    assert safe.statements[1].lstrip().startswith("TRUNCATE TABLE")


def test_session_fixture_refuses_to_migrate_without_collection_guard_validation() -> None:
    source = (_ROOT / "packages/store/tests/conftest.py").read_text(encoding="utf-8")
    fixture = source[source.index("def migrated_store") : source.index("def phase88_writer_stores")]

    assert fixture.index("expected_target is None") < fixture.index("PostgresStore.connect")
    assert "Postgres test target was not validated before migration" in fixture
    assert fixture.index("destructive_postgres_guard.migrate") < fixture.index(
        "PostgresStore.connect"
    )


def test_socket_probe_uses_resolved_host_and_port_to_distinguish_clusters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connections = []

    class Result:
        def fetchone(self) -> tuple[str, None, None, str]:
            return "mip_test", None, None, "on"

    class Connection:
        def __init__(self, socket: str) -> None:
            self.info = SimpleNamespace(host=socket, port=5432)

        def __enter__(self) -> Connection:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, _statement: str) -> Result:
            return Result()

    def connect(dsn: str, **_kwargs: object) -> Connection:
        connection = Connection(str(psycopg.conninfo.conninfo_to_dict(dsn)["host"]))
        connections.append(connection)
        return connection

    monkeypatch.setattr(psycopg, "connect", connect)

    runtime = "host=/socket/a dbname=mip_test"
    migration = "host=/socket/b dbname=mip_test"
    with pytest.raises(pytest.UsageError, match="target different servers"):
        _VALIDATE(runtime, migration, "mip_test", probe=_PROBE)

    assert [connection.info.host for connection in connections] == ["/socket/a", "/socket/b"]


@pytest.mark.parametrize(
    "family",
    (
        "truncate",
        "create-role",
        "alter-role",
        "drop-role",
        "create-database",
        "drop-database",
        "create-schema",
        "drop-schema",
    ),
)
def test_guard_rechecks_retrieval_connection_before_every_destructive_family(
    family: str,
) -> None:
    expected = ("mip_retrieval_test", "127.0.0.1", 5432)
    guard = _GUARD(primary=None, retrieval=expected)

    class Result:
        def fetchone(self) -> tuple[str, str, int]:
            return "mip", "127.0.0.1", 5432

    class Connection:
        info = SimpleNamespace(host="127.0.0.1", port=5432)

        def __init__(self) -> None:
            self.statements: list[str] = []

        def execute(self, statement: str) -> Result:
            self.statements.append(statement)
            return Result()

    connection = Connection()
    with pytest.raises(pytest.UsageError, match=f"changed before {family}"):
        guard.execute(
            connection,
            "MUTATION MUST NOT RUN",
            scope="retrieval",
            family=family,
        )

    assert len(connection.statements) == 1
    assert connection.statements[0].startswith("SELECT current_database()")


def test_guard_reprobes_both_dsns_immediately_before_migration() -> None:
    expected = ("mip_retrieval_test", "127.0.0.1", 5432)
    guard = _GUARD(primary=None, retrieval=expected)
    runtime = "postgresql://runtime:secret@127.0.0.1/mip_retrieval_test"
    migration = "postgresql://migration:secret@127.0.0.1/mip_retrieval_test"
    probes: list[str] = []
    migrated = False

    def probe(dsn: str) -> tuple[str, str, int]:
        probes.append(dsn)
        return expected if dsn == runtime else ("mip", "127.0.0.1", 5432)

    def operation() -> None:
        nonlocal migrated
        migrated = True

    with pytest.raises(pytest.UsageError, match="changed before migration"):
        guard.migrate(runtime, migration, operation, scope="retrieval", probe=probe)

    assert probes == [runtime, migration]
    assert migrated is False


def test_every_destructive_test_path_uses_the_central_guard() -> None:
    paths = tuple(
        path
        for path in sorted((_ROOT / "packages").glob("**/tests/**/*.py"))
        if path != Path(__file__)
    )
    destructive_families = {
        "TRUNCATE ": "truncate",
        "CREATE ROLE ": "create-role",
        "ALTER ROLE ": "alter-role",
        "DROP ROLE ": "drop-role",
        "CREATE DATABASE ": "create-database",
        "DROP DATABASE ": "drop-database",
        "CREATE SCHEMA ": "create-schema",
        "DROP SCHEMA ": "drop-schema",
    }

    for path in paths:
        relative = str(path.relative_to(_ROOT))
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {
            child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute) and node.func.attr == "execute" and node.args:
                owner = node.func.value
                guarded = isinstance(owner, ast.Name) and owner.id == "destructive_postgres_guard"
                sql_index = 1 if guarded else 0
                text = _literal_sql(node.args[sql_index]) if len(node.args) > sql_index else None
                prefix = next(
                    (
                        candidate
                        for candidate in destructive_families
                        if text and text.lstrip().upper().startswith(candidate)
                    ),
                    None,
                )
                if prefix is not None:
                    assert guarded, (
                        f"{relative}:{node.lineno} bypasses the destructive Postgres guard"
                    )
                    family = next(
                        (
                            keyword.value.value
                            for keyword in node.keywords
                            if keyword.arg == "family"
                            and isinstance(keyword.value, ast.Constant)
                            and isinstance(keyword.value.value, str)
                        ),
                        None,
                    )
                    assert family == destructive_families[prefix], (
                        f"{relative}:{node.lineno} labels {prefix.strip()} as {family!r}"
                    )
            function_name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else ""
            )
            postgres_store_connect = (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "connect"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "PostgresStore"
            )
            migrate_keyword = next(
                (keyword.value for keyword in node.keywords if keyword.arg == "migrate"), None
            )
            default_migrating_connect = postgres_store_connect and migrate_keyword is None
            explicit_migrating_connect = function_name == "connect" and any(
                keyword.arg == "migrate"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is True
                for keyword in node.keywords
            )
            migrating_connect = default_migrating_connect or explicit_migrating_connect
            if migrating_connect and _uses_only_fake_postgres_connections(node, parents):
                continue
            if (
                function_name
                in {
                    "migrate_database",
                    "apply_migrations",
                    "apply_primary_migrations",
                }
                or migrating_connect
            ):
                ancestor = parents.get(node)
                while ancestor is not None and not (
                    isinstance(ancestor, ast.Call)
                    and isinstance(ancestor.func, ast.Attribute)
                    and ancestor.func.attr == "migrate"
                ):
                    ancestor = parents.get(ancestor)
                assert ancestor is not None, (
                    f"{relative}:{node.lineno} bypasses the migration recheck"
                )
        for source_line, embedded in _embedded_python_trees(tree):
            _assert_embedded_migrations_are_disabled(relative, source_line, embedded)


def _embedded_python_trees(tree: ast.Module) -> tuple[tuple[int, ast.Module], ...]:
    embedded: list[tuple[int, ast.Module]] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "PostgresStore.connect(" in node.value
        ):
            continue
        try:
            candidate = ast.parse(textwrap.dedent(node.value))
        except SyntaxError:
            continue
        embedded.append((node.lineno, candidate))
    return tuple(embedded)


def _assert_embedded_migrations_are_disabled(
    relative: str, source_line: int, tree: ast.Module
) -> None:
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "connect"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "PostgresStore"
        ):
            continue
        migrate_keyword = next(
            (keyword.value for keyword in node.keywords if keyword.arg == "migrate"), None
        )
        assert isinstance(migrate_keyword, ast.Constant) and migrate_keyword.value is False, (
            f"{relative}:{source_line} embedded PostgresStore.connect may run migrations"
        )


def test_embedded_process_code_cannot_hide_a_default_migration() -> None:
    tree = ast.parse('code = """\\nstore = PostgresStore.connect(dsn)\\n"""')
    embedded = _embedded_python_trees(tree)
    assert len(embedded) == 1
    with pytest.raises(AssertionError, match="embedded PostgresStore.connect may run migrations"):
        _assert_embedded_migrations_are_disabled("example.py", embedded[0][0], embedded[0][1])


def test_destructive_sql_discovery_sees_formatted_composed_and_schema_statements() -> None:
    expressions = (
        "sql.SQL('CREATE ROLE {} NOLOGIN').format(sql.Identifier(name))",
        "psycopg.sql.SQL('DROP DATABASE {}').format(database)",
        "sql.SQL('CREATE ' + 'SCHEMA {}').format(schema)",
        "f'DROP SCHEMA {schema} CASCADE'",
    )
    assert [
        _literal_sql(ast.parse(expression, mode="eval").body) for expression in expressions
    ] == [
        "CREATE ROLE {} NOLOGIN",
        "DROP DATABASE {}",
        "CREATE SCHEMA {}",
        "DROP SCHEMA {} CASCADE",
    ]


def _literal_sql(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            value.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
            else "{}"
            for value in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _literal_sql(node.left)
        right = _literal_sql(node.right)
        return left + right if left is not None and right is not None else None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "format":
            return _literal_sql(node.func.value)
        if node.func.attr == "SQL" and node.args:
            return _literal_sql(node.args[0])
    return None


def _uses_only_fake_postgres_connections(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    ancestor = parents.get(node)
    while ancestor is not None and not isinstance(
        ancestor, (ast.FunctionDef, ast.AsyncFunctionDef)
    ):
        ancestor = parents.get(ancestor)
    if ancestor is None:
        return False
    for candidate in ast.walk(ancestor):
        if (
            not isinstance(candidate, ast.Call)
            or len(candidate.args) < 2
            or candidate.lineno >= getattr(node, "lineno", 0)
        ):
            continue
        if not (
            isinstance(candidate.func, ast.Attribute)
            and candidate.func.attr == "setattr"
            and isinstance(candidate.func.value, ast.Name)
            and candidate.func.value.id == "monkeypatch"
        ):
            continue
        target = candidate.args[0]
        if (
            isinstance(target, ast.Constant)
            and target.value == "mip_store.postgres.psycopg.connect"
        ):
            return True
    return False


def test_fake_connection_exemption_applies_only_after_the_exact_patch() -> None:
    tree = ast.parse(
        """
def probe(monkeypatch):
    before = PostgresStore.connect(dsn, migrate=True)
    monkeypatch.setattr("mip_store.postgres.psycopg.connect", fake_connect)
    after = PostgresStore.connect(dsn, migrate=True)
"""
    )
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "connect"
    ]
    assert len(calls) == 2
    assert not _uses_only_fake_postgres_connections(calls[0], parents)
    assert _uses_only_fake_postgres_connections(calls[1], parents)
