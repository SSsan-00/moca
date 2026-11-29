"""Reproduce the SQL note-binding equivalence controls without Junie or a database."""

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from create_fixture import generate_php

HERE = Path(__file__).resolve().parent
NULLABLE_NOTE = "fixture:nullable-request-note"
# Expected source expressions for this fixed synthetic C# scaffold.
# The PHP statements are extracted independently below, not copied from the target.
PLANS = (
    ("Summary", "SELECT COUNT(*) AS count, COALESCE(", {
        ":t": "request.Tenant", ":c": "request.Customer", ":cancel": '"cancelled"', ":refund": '"refunded"',
    }),
    ("Credit", "SELECT COALESCE(", {
        ":t": "request.Tenant", ":c": "request.Customer", ":open": '"open"', ":partial": '"partial"',
    }),
    ("PlaceOrder", "INSERT INTO orders(", {
        ":t": "request.Tenant", ":o": "request.OrderId", ":c": "request.Customer", ":s": "request.Sku",
        ":q": "request.Quantity", ":a": "request.Total", ":v": '"open"', ":n": NULLABLE_NOTE,
        ":p": "request.Policy",
    }),
    ("RefundOrder", "UPDATE orders SET paid=0,", {
        ":s": '"refunded"', ":t": "request.Tenant", ":o": "request.OrderId",
    }),
)
COALESCE = "(object?)request.Note ?? DBNull.Value"
CONDITIONAL = "request.Note is null ? System.DBNull.Value : request.Note"


def expected_plans():
    php, _ = generate_php(2_000)
    assert hashlib.sha256(php.encode("utf-8")).hexdigest() == (
        "8181a4f0e303df0bb97ac1a8d3b690ef26c9f1e2cfaa5fbc3d82187a8457ebd3"
    )
    literals = set(re.findall(r"'((?:SELECT|INSERT|UPDATE|DELETE)\b[^']*)'", php))
    plans = {}
    for method, prefix, parameters in PLANS:
        sql, = (statement for statement in literals if statement.startswith(prefix))
        assert set(re.findall(r":[A-Za-z_]\w*", sql)) == parameters.keys()
        plans[method] = sql, parameters
    return plans


def render(plans, nullable_expression):
    lines = ["using System.Data.Common;", "namespace Migration;", "public static class BusinessService", "{"]
    for method, (sql, bindings) in plans.items():
        lines += [
            f"    public static DbCommand {method}(DbConnection db, DbTransaction transaction, Request request)",
            "    {",
            "        var command = db.CreateCommand();",
            "        command.Transaction = transaction;",
            f"        command.CommandText = {json.dumps(sql)};",
        ]
        for name, value in bindings.items():
            value = nullable_expression if value == NULLABLE_NOTE else value
            lines.append(f"        command.AddWithValue({json.dumps(name)}, {value});")
        lines += ["        return command;", "    }"]
    return "\n".join([*lines, "}", ""])


def run(args, cwd):
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=60)
    if result.returncode:
        raise RuntimeError(result.stdout + result.stderr)
    return result.stdout


def verify(root):
    (root / "global.json").write_text(
        '{"sdk":{"version":"9.0.100","rollForward":"latestFeature","allowPrerelease":false}}\n', encoding="utf-8")
    (root / "NuGet.Config").write_text(
        "<configuration><packageSources><clear /></packageSources></configuration>\n", encoding="utf-8")
    assert run(["dotnet", "--version"], root).strip().startswith("9.")
    judge = root / "judge"
    fixture = root / "fixture"
    judge.mkdir()
    fixture.mkdir()
    shutil.copyfile(HERE / "InspectSqlCommands.cs.tpl", judge / "Program.cs")
    sdk_project = (HERE / "Inspect.csproj").read_text(encoding="utf-8")
    (judge / "Inspect.csproj").write_text(sdk_project.replace("net10.0", "net9.0"), encoding="utf-8")
    run(["dotnet", "build", "-c", "Release", "-v", "quiet", "-m:1", "-p:UseSharedCompilation=false"], judge)
    inspector = judge / "bin/Release/net9.0/Inspect.dll"
    contracts = fixture / "Contracts.cs"
    contracts.write_text((HERE / "ParameterBinding.cs").read_text(encoding="utf-8") + """
public sealed record Request(string Tenant, string Customer, string OrderId, string Sku,
    int Quantity, long Total, string? Note, int Policy);
""", encoding="utf-8")
    target = fixture / "BusinessService.cs"
    plans = expected_plans()
    controls = (
        ("coalescing", COALESCE, []),
        ("equivalent conditional", CONDITIONAL, []),
        ("empty string for null", 'request.Note is null ? "" : request.Note', [("PlaceOrder", ":n")]),
        ("swapped branches", "request.Note is null ? (object?)request.Note! : System.DBNull.Value", [("PlaceOrder", ":n")]),
        ("different non-null property", "request.Note is null ? System.DBNull.Value : request.Tenant", [("PlaceOrder", ":n")]),
        ("different null test", "request.Tenant is null ? System.DBNull.Value : request.Note!", [("PlaceOrder", ":n")]),
    )
    for label, expression, expected_errors in controls:
        target.write_text(render(plans, expression), encoding="utf-8")
        rows = json.loads(run(["dotnet", str(inspector), str(target), str(contracts)], root))
        assert len(rows) == len(plans) and {r["name"] for r in rows} == plans.keys()
        errors = []
        for row in rows:
            name = row["name"]
            sql, expected = plans[name]
            assert row["sql"] == [sql], (label, name, "changed SQL")
            bindings = {p["name"]: p["value"] for p in row["parameters"]}
            assert len(bindings) == len(row["parameters"]) and bindings.keys() == expected.keys(), name
            errors += [(name, key) for key, value in expected.items() if bindings[key] != value]
        assert errors == expected_errors, (label, errors)
        print(label, "matched", expected_errors)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="moca-four-sql-controls-") as temporary:
        verify(Path(temporary))
