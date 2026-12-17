from conftest import PLACE_ORDER_SQL

from sprocguard.analysis import (
    analyze_risks,
    count_branches,
    inspect_procedure,
    strip_comments_and_strings,
    strip_comments_and_strings_pg,
    suggest_cases,
    type_decl,
    write_targets_from_text,
)


def codes(sql):
    return {r.code: r.severity for r in analyze_risks(sql)}


def test_strip_removes_comments_and_strings():
    sql = "SELECT 1 -- xp_cmdshell\n/* outer /* nested */ GETDATE() */ SELECT 'ROLLBACK', N'it''s'"
    out = strip_comments_and_strings(sql)
    assert "xp_cmdshell" not in out and "GETDATE" not in out and "ROLLBACK" not in out
    assert out.count("''") == 2


def test_strip_pg_removes_comments_and_strings_in_body():
    sql = """
    CREATE OR REPLACE FUNCTION public.run_job(p_id int)
    RETURNS void
    LANGUAGE plpgsql
    AS $body$
    DECLARE
        -- dblink('conn', 'SELECT 1')
        /* outer /* nested dblink('inner') */ */
        v_esc text := E'it\\'s COPY t TO PROGRAM ''sh''';
        v_lit text := $$COPY t TO PROGRAM 'rm -rf /'$$;
        v_tag text := $q$COPY t TO PROGRAM 'id'$q$;
    BEGIN
        SELECT * FROM "My Table" WHERE id = $1;
        PERFORM dblink('live_conn', 'SELECT 1');
    END;
    $body$;
    """
    out = strip_comments_and_strings_pg(sql)
    assert "COPY" not in out
    assert "TO PROGRAM" not in out
    assert "nested" not in out
    assert "live_conn" not in out
    assert '"My Table"' in out
    assert "$1" in out
    assert "PERFORM dblink('', '')" in out


def test_strip_pg_outer_untagged_dollar_body_and_standalone_literals():
    fn = "CREATE FUNCTION f() RETURNS text AS $$ SELECT $1, E'a\\\\', 'b''c' $$ LANGUAGE sql;"
    fn_out = strip_comments_and_strings_pg(fn)
    assert "SELECT $1, '', ''" in fn_out

    standalone = "SELECT $$COPY t TO PROGRAM 'sh'$$, $lit$dblink('x')$lit$;"
    standalone_out = strip_comments_and_strings_pg(standalone)
    assert "COPY" not in standalone_out
    assert "dblink" not in standalone_out
    assert standalone_out.count("''") == 2


def test_strip_pg_preserves_double_quoted_identifiers_and_do_blocks():
    sql = 'DO $$ BEGIN SELECT * FROM "weird--name /* ok */", "a""b"; -- dblink(\'x\')\n END; $$;'
    out = strip_comments_and_strings_pg(sql)
    assert '"weird--name /* ok */"' in out
    assert '"a""b"' in out
    assert "dblink" not in out


def test_risks_ignore_comments_but_find_real_code():
    risks = codes(PLACE_ORDER_SQL)
    assert "external_side_effect" not in risks  # only mentioned in a comment
    assert "ddl" not in risks  # its own CREATE PROCEDURE header is not DDL it runs
    assert risks["nondeterministic"] == "info"
    assert risks["identity"] == "info"
    assert risks["error_paths"] == "info"


def test_blocking_and_warning_rules():
    assert (
        codes("EXEC msdb.dbo.sp_send_dbmail @recipients = 'a@b.c'")["external_side_effect"]
        == "block"
    )
    assert codes("SELECT * FROM SRV.Sales.dbo.Orders")["linked_server"] == "block"
    assert codes("EXEC sp_executesql @sql")["dynamic_sql"] == "warn"
    assert codes("EXEC (@sql)")["dynamic_sql"] == "warn"
    assert codes("EXEC (N'DELETE FROM dbo.T')")["dynamic_sql"] == "warn"
    assert codes("IF @@ERROR <> 0 ROLLBACK TRANSACTION")["inner_rollback"] == "warn"
    assert "linked_server" not in codes("SELECT o.Total, 1.5 FROM dbo.Orders o")
    assert "ddl" not in codes("CREATE TABLE #tmp (id int)")
    assert codes("CREATE TABLE dbo.Tmp (id int)")["ddl"] == "warn"


def test_write_targets_and_branches():
    targets = write_targets_from_text(
        PLACE_ORDER_SQL + "\nDELETE FROM #t; UPDATE o SET Total = 0 FROM dbo.Orders o;"
    )
    assert "dbo.Orders" in targets and "dbo.Products" in targets and "dbo.AuditLog" in targets
    assert "#t" not in targets
    assert "o" in targets  # alias; resolved (and discarded) against the catalog later
    assert count_branches(PLACE_ORDER_SQL) == 3  # IF, IF, THROW


def test_type_decl():
    assert type_decl("nvarchar", 100, 0, 0) == "nvarchar(50)"
    assert type_decl("varchar", -1, 0, 0) == "varchar(max)"
    assert type_decl("decimal", 9, 10, 2) == "decimal(10,2)"
    assert type_decl("datetime2", 8, 27, 7) == "datetime2(7)"
    assert type_decl("int", 4, 10, 0) == "int"


def test_inspect_procedure(db):
    info = inspect_procedure(db, "dbo.usp_PlaceOrder")
    assert info.writes == ["dbo.AuditLog", "dbo.Orders", "dbo.Products"]
    assert info.reads == ["dbo.Customers"]
    assert [p.name for p in info.parameters] == [
        "@CustomerId",
        "@ProductId",
        "@Quantity",
        "@OrderId",
    ]
    assert info.parameters[-1].is_output
    assert not info.blocked
    assert info.suggested_case_count == 5


def test_suggest_cases_uses_real_values(db):
    info = inspect_procedure(db, "dbo.usp_PlaceOrder")
    suggestion = suggest_cases(db, info)
    customer = suggestion["parameters"]["@CustomerId"]
    assert customer["real_values"] == [1, 2]
    assert customer["real_values_from"] == "dbo.Customers.CustomerId"
    assert None in customer["edge_values"]


def test_table_valued_parameter_blocks(db):
    db.procs["dbo.usp_placeorder"].table_type_params = ["@ProductId"]
    info = inspect_procedure(db, "dbo.usp_PlaceOrder")
    risk = next(r for r in info.risks if r.code == "table_valued_parameter")
    assert risk.severity == "block"
    assert risk.evidence == ["@ProductId"]
    assert info.blocked


PLPGSQL_BODY = """CREATE OR REPLACE FUNCTION public.place_order(p_customer integer, p_items integer[])
 RETURNS integer
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_item integer;
    v_total integer := 0;
BEGIN
    -- IF this comment were counted the number would be wrong
    /* WHILE LOOP CASE RAISE EXCEPTION */
    IF p_customer IS NULL THEN
        RAISE EXCEPTION 'customer is required';
    ELSIF p_customer < 0 THEN
        RAISE NOTICE 'negative id %', p_customer;
    END IF;
    FOREACH v_item IN ARRAY p_items LOOP
        v_total := v_total + CASE WHEN v_item > 10 THEN 2 ELSE 1 END;
    END LOOP;
    WHILE v_total > 100 LOOP
        v_total := v_total - 1;
    END LOOP;
    PERFORM $q$ IF ELSIF LOOP RAISE EXCEPTION $q$;
    RETURN v_total;
EXCEPTION WHEN unique_violation THEN
    RETURN -1;
END;
$function$
"""


def test_count_branches_plpgsql():
    from sprocguard.backends import POSTGRES

    # IF, RAISE EXCEPTION, ELSIF, FOREACH ... LOOP, CASE, WHILE ... LOOP, EXCEPTION WHEN.
    # END IF / END LOOP, RAISE NOTICE, comments and the dollar-quoted literal do not count,
    # and each loop counts once (on its LOOP keyword).
    assert count_branches(PLPGSQL_BODY, POSTGRES) == 7


def test_count_branches_plpgsql_elseif_alias_and_bare_loop():
    from sprocguard.backends import POSTGRES

    body = "BEGIN IF a THEN NULL; ELSEIF b THEN NULL; END IF; LOOP EXIT; END LOOP; END"
    assert count_branches(body, POSTGRES) == 3


def test_count_branches_defaults_to_sql_server():
    from sprocguard.backends import SQL_SERVER

    assert count_branches(PLACE_ORDER_SQL) == count_branches(PLACE_ORDER_SQL, SQL_SERVER) == 3
