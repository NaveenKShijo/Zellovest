"""Regression tests for reviewer-selected commercial terms."""

import subprocess
import sys
import unittest
from types import SimpleNamespace
from uuid import uuid4

from zellovest_workers.tasks.ap_audit import _reviewer_selected_term, _same_product


class ReviewerMappingTests(unittest.TestCase):
    """Check that explicit choices do not depend on product description matching."""

    def test_effective_term_can_have_different_description(self) -> None:
        """Select an effective reviewer term even when automatic matching fails."""
        line = SimpleNamespace(product_code=None, description="Enterprise subscription")
        term = SimpleNamespace(id=uuid4(), product_code=None, description="Annual plan")
        row = (term, SimpleNamespace(), SimpleNamespace())
        self.assertFalse(_same_product(line, term))
        self.assertIs(_reviewer_selected_term([row], str(term.id)), row)
        self.assertIsNone(_reviewer_selected_term([], str(term.id)))
        self.assertIsNone(_reviewer_selected_term([row], str(uuid4())))

    def test_audit_import_does_not_load_document_processing(self) -> None:
        """The API can import reconciliation without loading the OCR pipeline."""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from zellovest_workers.tasks.ap_audit import reconcile_invoice; "
                "assert 'pdfplumber' not in sys.modules; "
                "assert 'zellovest_workers.tasks.document_ocr' not in sys.modules",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
