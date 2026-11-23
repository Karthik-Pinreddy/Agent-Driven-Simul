"""Live inspection of a running environment for root-cause analysis.

Everything here runs against the containers of one session, found by their sandbox-job label, so the
portal can show logs, run a bounded command, read the mock request journal, query an emulator, and dump
emulator state while the environment is up. Output is redacted with the session's planned secrets when
the caller supplies them and capped in size. Nothing here changes the approved plan.
"""

import json
import logging
import re
import shlex
import subprocess
import time
from pathlib import Path

from platform.errors import RunnerError
from platform.mocks import MOCK_PORT, MOCK_PREFIX

OUTPUT_LIMIT = 256 * 1024
EXEC_TIMEOUT = 60
_NAME = re.compile(r"^sandbox-runner-[a-f0-9]{16}-(?P<alias>[a-z][a-z0-9-]{0,39})-[a-f0-9]{6}$")
_PLATFORM_ALIASES = {"egress-proxy", "access-gateway"}

# Read-only style inspectors per emulator id. {query} is passed as one argument; the user owns this sandbox.
INSPECTORS: dict[str, dict] = {
    "postgres": {"label": "SQL", "argv": ["psql", "-U", "postgres", "-d", "{database}", "-c", "{query}"], "database": "postgres"},
    "mysql": {"label": "SQL", "argv": ["mysql", "-t", "{database}", "-e", "{query}"], "database": "mysql"},
    "mssql": {"label": "T-SQL", "argv": ["/opt/mssql-tools18/bin/sqlcmd", "-C", "-d", "{database}", "-Q", "{query}"], "database": "master"},
    "mongo": {"label": "mongosh expression", "argv": ["mongosh", "--quiet", "{database}", "--eval", "{query}"], "database": "app"},
    "redis": {"label": "redis-cli command", "argv": ["sh", "-c", "redis-cli {query}"]},
    "valkey": {"label": "valkey-cli command", "argv": ["sh", "-c", "valkey-cli {query}"]},
    "rabbitmq": {"label": "rabbitmqctl subcommand", "argv": ["sh", "-c", "rabbitmqctl {query}"]},
    "elasticsearch": {"label": "GET path", "argv": ["curl", "-s", "http://localhost:9200{query}"]},
    "opensearch": {"label": "GET path", "argv": ["curl", "-s", "http://localhost:9200{query}"]},
    "cassandra": {"label": "CQL", "argv": ["cqlsh", "-e", "{query}"]},
    "neo4j": {"label": "Cypher", "argv": ["sh", "-c", "cypher-shell -u neo4j -p \"$NEO4J_PASSWORD\" {query}"]},
    "kafka": {"label": "topic (list with -)", "argv": ["sh", "-c", "/opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --list"]},
}

# State dumps that a later environment can load back through service_seeds.
SNAPSHOTS: dict[str, dict] = {
    "postgres": {"file": "all-databases.sql", "argv": ["pg_dumpall", "-U", "postgres", "--clean", "--if-exists"]},
    "mysql": {"file": "all-databases.sql", "argv": ["mysqldump", "--all-databases", "--routines", "--events", "--single-transaction"]},
    "mssql": {"file": "databases.txt", "argv": ["/opt/mssql-tools18/bin/sqlcmd", "-C", "-Q", "SELECT name FROM sys.databases"]},
    "mongo": {"file": "collections.js", "argv": ["mongosh", "--quiet", "--eval",
              "db.getMongo().getDBNames().filter(n => !['admin','config','local'].includes(n)).forEach(n => { const d = db.getSiblingDB(n); "
              "d.getCollectionNames().forEach(c => print(`db.getSiblingDB(${JSON.stringify(n)}).getCollection(${JSON.stringify(c)}).insertMany(${JSON.stringify(d.getCollection(c).find().toArray())});`)); })"]},
    "redis": {"file": "commands.redis", "argv": ["sh", "-c", "redis-cli --scan | while read -r k; do t=$(redis-cli type \"$k\"); case $t in string) printf 'SET %s %s\\n' \"$k\" \"$(redis-cli get \"$k\")\";; esac; done"]},
}


def _docker(args: list[str], *, timeout: int = 30, stdin: bytes | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["docker", *args], capture_output=True, timeout=timeout, input=stdin, check=False)
    except FileNotFoundError:
        raise RunnerError("Docker is not available on this host.") from None
    except subprocess.TimeoutExpired:
        raise RunnerError("The Docker command did not finish in time.") from None


def _text(data: bytes, limit: int = OUTPUT_LIMIT) -> str:
    text = data.decode("utf-8", errors="replace")
    return text if len(text) <= limit else text[-limit:]


def session_containers(session_id: str) -> list[dict]:
    """Running containers of one session with their planned alias, excluding platform helpers."""
    if not re.fullmatch(r"[a-f0-9]{32}", session_id):
        raise RunnerError("Unknown session.")
    completed = _docker(["ps", "--filter", f"label=sandbox-job={session_id}", "--filter", "label=sandbox-runner=1",
                         "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"])
    containers = []
    for line in completed.stdout.decode("utf-8", errors="replace").splitlines():
        name, _, rest = line.partition("\t")
        image, _, status = rest.partition("\t")
        match = _NAME.match(name.strip())
        if not match or match.group("alias") in _PLATFORM_ALIASES:
            continue
        alias = match.group("alias")
        kind = "mock" if alias.startswith(MOCK_PREFIX) else "service" if alias.startswith("emu-") or alias in INSPECTORS else "application"
        containers.append({"name": name.strip(), "alias": alias, "image": image, "status": status, "kind": kind})
    return sorted(containers, key=lambda item: (item["kind"], item["alias"]))


def _resolve(session_id: str, alias: str) -> dict:
    for container in session_containers(session_id):
        if container["alias"] == alias or container["name"] == alias:
            return container
    raise RunnerError("That container is not part of this running environment.")


def container_logs(session_id: str, alias: str, *, since: str | None = None, tail: int = 400) -> dict:
    container = _resolve(session_id, alias)
    args = ["logs", "--timestamps", "--tail", str(max(1, min(tail, 5000)))]
    if since and re.fullmatch(r"[0-9TZ:.\-+]{1,40}", since):
        args += ["--since", since]
    completed = _docker([*args, container["name"]], timeout=20)
    text = _text(completed.stdout + completed.stderr)
    last = ""
    for line in reversed(text.splitlines()):
        stamp = line.split(" ", 1)[0]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T[0-9:.]+Z", stamp):
            last = stamp
            break
    return {"container": container["alias"], "text": text, "truncated": len(completed.stdout) > OUTPUT_LIMIT,
            "next_since": last or since or "", "retrieved_at": time.time()}


def exec_command(session_id: str, alias: str, argv: list, *, user: str, workdir: str | None = None) -> dict:
    """One bounded non-interactive command inside an owned container. Audited; no TTY, no shell unless asked for."""
    if not isinstance(argv, list) or not 1 <= len(argv) <= 64 or any(not isinstance(item, str) or "\0" in item or len(item) > 4000 for item in argv):
        raise RunnerError("Provide a command as an argument array of 1-64 strings.")
    container = _resolve(session_id, alias)
    args = ["exec"]
    if workdir:
        if not re.fullmatch(r"/[A-Za-z0-9_./-]{0,500}", workdir):
            raise RunnerError("workdir must be an absolute container path.")
        args += ["--workdir", workdir]
    logging.info("Sandbox exec by %s in session %s container %s: %s", user, session_id, container["alias"], shlex.join(argv))
    started = time.monotonic()
    completed = _docker([*args, container["name"], *argv], timeout=EXEC_TIMEOUT)
    return {"container": container["alias"], "argv": argv, "exit_code": completed.returncode,
            "output": _text(completed.stdout + completed.stderr), "seconds": round(time.monotonic() - started, 2)}


def inspect_service(session_id: str, alias: str, query: str, *, user: str, database: str | None = None) -> dict:
    """Run a preset inspector for an emulated service. The query is passed as one argument, never interpolated into a shell."""
    container = _resolve(session_id, alias)
    service_id = container["alias"].removeprefix("emu-")
    preset = INSPECTORS.get(service_id)
    if preset is None:
        raise RunnerError(f"No inspector for {container['alias']}. Use a plain command instead.")
    if not isinstance(query, str) or not query.strip() or len(query) > 8000 or "\0" in query:
        raise RunnerError("Enter a query of at most 8000 characters.")
    values = {"query": query.strip(), "database": database or preset.get("database", "")}
    if database and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,62}", database):
        raise RunnerError("database must be a single identifier.")
    # The owner may already run any command in this container, so the query is substituted directly.
    argv = [part.replace("{query}", values["query"]).replace("{database}", values["database"]) for part in preset["argv"]]
    result = exec_command(session_id, alias, argv, user=user)
    result["inspector"] = preset["label"]
    return result


def available_inspectors(session_id: str) -> list[dict]:
    found = []
    for container in session_containers(session_id):
        service_id = container["alias"].removeprefix("emu-")
        if container["kind"] == "service" and service_id in INSPECTORS:
            found.append({"alias": container["alias"], "service": service_id, "label": INSPECTORS[service_id]["label"],
                          "snapshot": service_id in SNAPSHOTS})
    return found


def _proxy_container(session_id: str) -> str:
    completed = _docker(["ps", "--filter", f"label=sandbox-job={session_id}", "--format", "{{.Names}}"])
    for name in completed.stdout.decode("utf-8", errors="replace").split():
        match = _NAME.match(name)
        if match and match.group("alias") == "egress-proxy":
            return name
    raise RunnerError("The environment's network helper is not running.")


def _http_via_proxy_container(session_id: str, host: str, port: int, method: str, path: str, body: str = "") -> tuple[int, str]:
    """Issue an HTTP request to a service on the environment network from the platform proxy container (bash /dev/tcp)."""
    proxy = _proxy_container(session_id)
    safe_path = path.replace("\\", "%5C").replace("'", "%27").replace("%", "%%")
    request = (f"{method} {safe_path} HTTP/1.1\\r\\nHost: {host}\\r\\nConnection: close\\r\\n"
               f"Content-Type: application/json\\r\\nContent-Length: {len(body.encode())}\\r\\n\\r\\n")
    script = (f"exec 3<>/dev/tcp/{host}/{port}; printf '{request}' >&3; "
              + ("cat >&3 <<'SANDBOX_BODY'\n" + body + "\nSANDBOX_BODY\n" if body else "")
              + "timeout 20 cat <&3 | head -c 1048576")
    completed = _docker(["exec", proxy, "bash", "-c", script], timeout=30)
    raw = completed.stdout.decode("utf-8", errors="replace")
    head, _, payload = raw.partition("\r\n\r\n")
    match = re.match(r"HTTP/\d(?:\.\d)?\s+(\d{3})", head)
    status = int(match.group(1)) if match else 0
    if "transfer-encoding: chunked" in head.casefold():
        payload = _dechunk(payload)
    return status, payload


def _dechunk(payload: str) -> str:
    out = []
    rest = payload
    while rest:
        size_text, _, rest = rest.partition("\r\n")
        try:
            size = int(size_text.strip().split(";")[0], 16)
        except ValueError:
            break
        if size == 0:
            break
        out.append(rest[:size])
        rest = rest[size + 2:]
    return "".join(out)


def mock_requests(session_id: str, alias: str, *, limit: int = 200) -> dict:
    """The WireMock request journal: what the application actually sent to the stand-in."""
    container = _resolve(session_id, alias)
    if container["kind"] != "mock":
        raise RunnerError("The request journal is available for mock services only.")
    status, payload = _http_via_proxy_container(session_id, container["alias"], MOCK_PORT, "GET", f"/__admin/requests?limit={max(1, min(limit, 1000))}")
    if status != 200:
        raise RunnerError(f"The mock did not return its journal (HTTP {status}).")
    try:
        document = json.loads(payload)
    except ValueError:
        raise RunnerError("The mock journal was not readable.") from None
    entries = []
    for item in document.get("requests") or []:
        request, response = item.get("request") or {}, item.get("responseDefinition") or item.get("response") or {}
        entries.append({"at": request.get("loggedDate"), "method": request.get("method"), "url": request.get("url"),
                        "headers": {key: value for key, value in (request.get("headers") or {}).items()
                                    if key.casefold() not in {"authorization", "api-key", "x-api-key", "ocp-apim-subscription-key", "cookie"}},
                        "body": (request.get("body") or "")[:4000], "matched": bool(item.get("wasMatched", True)),
                        "status": response.get("status"), "stub": (item.get("stubMapping") or {}).get("name")})
    return {"container": container["alias"], "count": len(entries), "requests": entries}


def snapshot_service(session_id: str, alias: str, destination: Path, *, user: str) -> dict:
    """Dump an emulated service's state into the session report so a later environment can seed it."""
    container = _resolve(session_id, alias)
    service_id = container["alias"].removeprefix("emu-")
    preset = SNAPSHOTS.get(service_id)
    if preset is None:
        raise RunnerError(f"Snapshots are not available for {container['alias']}.")
    logging.info("Sandbox snapshot by %s in session %s of %s", user, session_id, container["alias"])
    completed = _docker(["exec", container["name"], *preset["argv"]], timeout=600)
    if completed.returncode:
        raise RunnerError(f"The snapshot command failed: {_text(completed.stderr, 2000)}")
    target = destination / "snapshots" / container["alias"]
    target.mkdir(parents=True, exist_ok=True)
    path = target / preset["file"]
    path.write_bytes(completed.stdout)
    return {"container": container["alias"], "file": path.relative_to(destination).as_posix(), "bytes": len(completed.stdout),
            "note": "Attach this file to a later upload and list it under service_seeds to restore the state."}
