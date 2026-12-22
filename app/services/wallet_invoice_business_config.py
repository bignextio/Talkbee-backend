"""The business issuing EmoTalker coin-purchase invoices, and its GST treatment.

Seller details are copied from the GST registration certificate (Form GST
REG-06) of FINZO SERVICE PRIVATE LIMITED, GSTIN 32AAGCF6888G1ZC, issued
04/12/2025.

Tax treatment:
- Coin packs are online content, SAC 998439, taxed at 18% GST, with the
  package price including tax.
- Customers are unregistered (B2C) and no customer address is collected. Under
  IGST Act s.12(2)(b)(ii) the place of supply is then the supplier's location,
  Kerala, so every sale is intra-state: CGST 9% + SGST 9%.
- GST Rule 46(e) requires the address of an unregistered buyer only when the
  taxable value is Rs 50,000 or more. Larger purchases go to review instead.
- Bonus coins are free; tax is on the amount paid.

Issued invoices keep their own copy of these values, so changing anything here
needs a new POLICY_VERSION. Never edit the values of an existing version.
"""

from decimal import Decimal

from app.schemas.wallet_invoice_financial import FinancialPolicy, Seller, State

POLICY_VERSION = "finzo.gst18.v1"
ISSUER_SCOPE = "finzo-32aagcf6888g1zc"
INVOICE_SERIES = "EMT"  # EMT/26-27/0001
SELLER_GSTIN = "32AAGCF6888G1ZC"
KERALA = State(name="Kerala", code="32")
UNADDRESSED_LIMIT = Decimal("50000.00")

SELLER = Seller(
    legal_name="FINZO SERVICE PRIVATE LIMITED",
    address=(
        "Building No. 373/Y, Room No. 312, 3rd Floor",
        "Sreekrishna Shopping Complex, Allapara, Valayanchirangara",
        "Perumbavoor, Ernakulam, Kerala 683556",
    ),
    state=KERALA,
    gstin=SELLER_GSTIN,
)

POLICY = FinancialPolicy(
    version=POLICY_VERSION,
    seller=SELLER,
    regime="domestic_taxable",
    supply="intra_state",
    sac="998439",
    components=(
        {"name": "CGST", "rate": Decimal("9")},
        {"name": "SGST", "rate": Decimal("9")},
    ),
    total_rate=Decimal("18"),
    tax_inclusive=True,
    reverse_charge=False,
    rounding="total_tax_half_up_cgst_first",
)

# Policy versions whose issued invoices may be rendered and emailed.
PRODUCTION_POLICY_VERSIONS = frozenset({POLICY_VERSION})
