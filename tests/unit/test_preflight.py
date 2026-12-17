from types import SimpleNamespace

from postgrest.exceptions import APIError

from scripts.preflight import REQUIRED_TABLES, check_database, check_settings


def settings(**over):
    base = dict(is_production=True, environment="production", razorpay_mode="live", supabase_publishable_key="sb_publishable_x",
                require_confirmed_email=True, cors_origin_list=["https://app.example.com"])
    return SimpleNamespace(**{**base, **over})


def test_a_healthy_production_setup_has_no_findings():
    assert check_settings(settings()) == []


def test_blocking_problems_are_errors_and_soft_ones_warnings():
    levels = dict((m.split(":")[0].split(" ")[0], lvl) for lvl, m in check_settings(
        settings(razorpay_mode="dummy", supabase_publishable_key=None, is_production=False, environment="development")))
    assert levels["RAZORPAY_MODE=dummy"] == "ERROR" and levels["SUPABASE_PUBLISHABLE_KEY"] == "ERROR" and levels["ENVIRONMENT"] == "WARN"
    assert any(lvl == "WARN" and "test" in m for lvl, m in check_settings(settings(razorpay_mode="test")))


class Db:
    def __init__(self, missing=(), missing_columns=(), convert_error="lead_not_found"):
        self.missing, self.missing_columns, self.convert_error = set(missing), set(missing_columns), convert_error

    def table(self, name):
        db = self

        class Q:
            def select(self, cols):
                self.cols = cols
                return self
            def limit(self, _): return self
            def execute(self):
                if name in db.missing or (name, self.cols) in db.missing_columns:
                    raise APIError({"message": "relation does not exist", "code": "42P01"})
        return Q()

    def rpc(self, name, args):
        err = self.convert_error
        return SimpleNamespace(execute=lambda: (_ for _ in ()).throw(APIError({"message": err, "code": "P0001"})))


def test_all_migrations_applied_is_clean():
    assert check_database(Db()) == []


def test_a_skipped_migration_names_the_file_to_run():
    out = check_database(Db(missing=["appointments", "invoice_payments"]))
    text = " ".join(m for _, m in out)
    assert "007_scheduling.sql" in text and "009_billing.sql" in text and "005_crm.sql" not in text and all(l == "ERROR" for l, _ in out)
    assert any("006_profiles.sql" in m for _, m in check_database(Db(missing_columns=[("contacts", "caseload_type")])))
    assert any("function 'convert_lead'" in m for _, m in check_database(Db(convert_error="function does not exist")))
    assert set(REQUIRED_TABLES) == {f"00{i}_" + n for i, n in [(1, "products.sql"), (2, "orders.sql"), (3, "checkout_status.sql"), (4, "audit_log.sql"),
                                                                 (5, "crm.sql"), (6, "profiles.sql"), (7, "scheduling.sql"), (8, "therapy.sql"), (9, "billing.sql")]} \
        | {"014_prescriptions.sql", "016_tasks.sql"}
