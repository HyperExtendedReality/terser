import unittest
from pathlib import Path

from runtime import command_handlers as ch

FIX = Path(__file__).parent / "fixtures" / "handlers"

# (fixture, command, minimum measured saving as a fraction of characters)
CASES = [
    ("kubectl_describe_pod.txt", "kubectl describe pod web", 0.40),
    ("kubectl_apply.txt", "kubectl apply -f manifests/", 0.50),
    ("helm_install.txt", "helm install web ./chart", 0.50),
    ("gh_pr_list.txt", "gh pr list", 0.15),
    ("gh_run_list.txt", "gh run list", 0.30),
    ("gh_pr_checks.txt", "gh pr checks 12", 0.60),
    ("make_build.txt", "make -j4", 0.80),
    ("golangci_lint.txt", "golangci-lint run ./...", 0.10),
    ("curl_include.txt", "curl -i https://example.com/api", 0.20),
    ("psql_table.txt", "psql -c 'select * from users'", 0.12),
    ("aws_table.txt", "aws ec2 describe-instances --output table", 0.30),
    ("aws_s3_ls.txt", "aws s3 ls s3://bucket/logs/ --recursive", 0.60),
]


def read(name):
    return (FIX / name).read_text(encoding="utf-8")


class ExtraHandlerSavings(unittest.TestCase):
    def test_minimum_measured_saving_per_handler(self):
        for fixture, command, floor in CASES:
            with self.subTest(fixture):
                text = read(fixture)
                out = ch.compress(command, text)
                saving = 1 - len(out) / len(text)
                self.assertGreaterEqual(saving, floor, f"{fixture}: saved {saving:.2f}")

    def test_every_removal_is_counted_or_summarized(self):
        for fixture, command, _ in CASES:
            with self.subTest(fixture):
                out = ch.compress(command, read(fixture))
                self.assertRegex(out, r"\[terser: |\(\d+\)|applied \d+|\|")

    def test_failed_commands_untouched(self):
        for fixture, command, _ in CASES:
            with self.subTest(fixture):
                text = read(fixture)
                self.assertEqual(ch.compress(command, text, returncode=1), text)

    def test_signal_lines_survive(self):
        self.assertIn("Warning: resource ingresses/web", ch.compress("kubectl apply -f x", read("kubectl_apply.txt")))
        self.assertIn("Readiness probe failed", ch.compress("kubectl describe pod w", read("kubectl_describe_pod.txt")))
        self.assertIn("warning: unused variable", ch.compress("make", read("make_build.txt")))
        out = ch.compress("gh pr checks 1", read("gh_pr_checks.txt"))
        self.assertIn("lint\tfail", out)
        self.assertIn("e2e\tpending", out)
        self.assertIn("completed	failure	Break build	CI	fix/x	push	999", ch.compress("gh run list", read("gh_run_list.txt")))
        lint = ch.compress("golangci-lint run", read("golangci_lint.txt"))
        self.assertEqual(lint.count("Error return value"), 10)
        self.assertIn("S1000", lint)
        self.assertIn("errcheck=10", lint)

    def test_curl_error_status_keeps_all_headers_and_cookie_names(self):
        text = "HTTP/1.1 503 Service Unavailable\r\nretry-after: 30\r\nserver: x\r\nx-trace: abc\r\n\r\noops\n" * 1
        out = ch.compress("curl -i https://x", text.replace("\r\n", "\n") + "padding line\n" * 40)
        self.assertIn("x-trace: abc", out)
        ok = ch.compress("curl -i https://x", read("curl_include.txt"))
        self.assertIn("content-type: application/json", ok)
        self.assertIn("set-cookie: session=<omitted>", ok)
        self.assertNotIn("abcdef123456", ok)
        self.assertIn('{"status":"ok","count":3}', ok)

    def test_psql_rows_preserved_in_order(self):
        out = ch.compress("psql -c q", read("psql_table.txt"))
        self.assertIn("1000 | user000 | user000@example.com | 2024-11-01 10:00:00", out)
        self.assertIn("(40 rows)", out)
        self.assertEqual(sum(1 for ln in out.splitlines() if ln.startswith("10")), 40)

    def test_s3_ls_reports_totals(self):
        out = ch.compress("aws s3 ls s3://b --recursive", read("aws_s3_ls.txt"))
        self.assertIn("120 objects", out)
        self.assertIn(f"{sum(1000 + i * 7 for i in range(120))} bytes", out)

    def test_not_picked_for_machine_readable_variants(self):
        text = read("gh_pr_list.txt")
        self.assertEqual(ch.compress("gh pr list --json number,title", text), text)
        self.assertEqual(ch.compress("kubectl apply -f x.yaml -o yaml", read("kubectl_apply.txt")), read("kubectl_apply.txt"))
        self.assertEqual(ch.compress("curl https://x/api", read("curl_include.txt")), read("curl_include.txt"))
        self.assertEqual(ch.compress("psql -A -c q", read("psql_table.txt")), read("psql_table.txt"))
        self.assertEqual(ch.compress("aws s3 cp a b", read("aws_s3_ls.txt")), read("aws_s3_ls.txt"))

    def test_registered_for_command_filters(self):
        for name in ("kubectl-describe", "helm", "gh-list", "make", "golangci-lint", "curl-headers", "psql", "aws"):
            self.assertIn(name, ch.HANDLERS)


if __name__ == "__main__":
    unittest.main()
