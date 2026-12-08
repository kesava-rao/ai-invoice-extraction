"""The shape every extractor must return. Claude is constrained to this schema
through structured outputs, so its answer always parses."""

from __future__ import annotations

from pydantic import BaseModel, Field


class LineItem(BaseModel):
    description: str
    quantity: float
    unit_price: float = Field(description="Price per unit before tax")
    amount: float = Field(description="Line total before tax, as printed")


class Invoice(BaseModel):
    vendor_name: str = Field(description="Company that issued the invoice")
    vendor_gstin: str | None = Field(None, description="Vendor GSTIN / tax ID if printed, else null")
    invoice_number: str
    invoice_date: str = Field(description="Normalised to YYYY-MM-DD")
    due_date: str | None = Field(None, description="Normalised to YYYY-MM-DD, null if not printed")
    currency: str = Field(description="ISO 4217 code, e.g. INR, USD")
    bill_to: str | None = Field(None, description="Customer company name")
    po_number: str | None = Field(None, description="Buyer's purchase order number if printed, else null")
    line_items: list[LineItem]
    subtotal: float = Field(description="Sum before tax, as printed")
    tax_amount: float = Field(description="Total tax as printed (all GST components added together)")
    total: float = Field(description="Grand total as printed")
