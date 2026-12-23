#!/usr/bin/env python3
"""Car-deal math checker (stdlib only).

Use this to check a dealer's arithmetic.

Subcommands:
  loan   Amortized loan payment, total interest, total of payments.
  lease  Lease payment from net cap cost, residual, money factor; total outlay.
  mf     Convert money factor <-> APR (APR ~= MF * 2400).
  trade  Compare dealer trade-in (with sales-tax credit) vs outside cash offer.
  quote  Recompute an OTD total from a JSON file (see quote-schema.json); compare to stated OTD.

Money is computed with decimal arithmetic and rounded to cents, halves up.
Tax treatment of leases and trade-ins varies by state; the output states the
assumption used.

Exit status: 0 done; 1 the quote lacks a vehicle price (quote) or a self-test
failed; 2 invalid input. A quote with mismatches still exits 0: read "matches"
and "flags".

Examples:
  python3 deal_math.py loan --principal 40000 --apr 6.36 --months 60
  python3 deal_math.py lease --msrp 50000 --selling-price 46000 --rebates 1500 --residual-pct 0.55 --mf 0.00125 --months 36 --down 0 --acq-fee 695 --tax-rate 0.07
  python3 deal_math.py mf --mf 0.0025
  python3 deal_math.py mf --apr 6.36
  python3 deal_math.py trade --trade-offer 19500 --outside-offer 20000 --tax-rate 0.08 --vehicle-price 40000
  python3 deal_math.py quote --file myquote.json [--json]
  python3 deal_math.py --selftest
"""
from __future__ import annotations

import argparse
import contextlib
import functools
import io
import json
import random
import sys
import tempfile
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from pathlib import Path

CENT = Decimal("0.01")
MONEY_TOLERANCE = CENT
MAX_AMOUNT = Decimal("1e12")
MAX_APR = Decimal("1e6")
MAX_MONTHS = 1200
MAX_MF = Decimal("0.02")  # exclusive
MAX_TAX_RATE = Decimal("0.5")
STATE_TRADE_NOTE = (
    "Assumes a full sales-tax credit on the trade; this varies by state; "
    "some states give no credit."
)


class InputError(ValueError):
    """An input value that cannot be used; the message is shown to the user."""


def _exact(func):
    """Run func with enough decimal precision that only explicit rounding matters."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with localcontext(Context(prec=80)):
            return func(*args, **kwargs)

    return wrapper


def _number(value: object, label: str) -> Decimal:
    """A finite Decimal from an int, float or Decimal."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise InputError(f"{label} must be a number, got {json.dumps(value, default=str)[:60]}")
    number = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
    if not number.is_finite():
        raise InputError(f"{label} must be a finite number")
    return number if number != 0 else Decimal(0)


def _nonneg(value: object, label: str, maximum: Decimal = MAX_AMOUNT) -> Decimal:
    number = _number(value, label)
    if number < 0:
        raise InputError(f"{label} must not be negative")
    if number > maximum:
        raise InputError(f"{label} is too large (limit {maximum:f})")
    return number


def _cents(value: Decimal) -> Decimal:
    """Round to cents, halves up. The first step removes division residue, so that
    an exact half-cent computed as ...4999999 is still treated as a half."""
    return value.quantize(Decimal("1e-30"), ROUND_HALF_UP).quantize(CENT, ROUND_HALF_UP)


def _amount(value: object, label: str) -> Decimal:
    return _cents(_nonneg(value, label))


def _months(months: object) -> int:
    if isinstance(months, bool) or not isinstance(months, int) or not 1 <= months <= MAX_MONTHS:
        raise InputError(f"months must be a whole number from 1 to {MAX_MONTHS}")
    return months


def _tax_rate(tax_rate: object) -> Decimal:
    rate = _number(tax_rate, "tax rate")
    if not 0 <= rate <= MAX_TAX_RATE:
        raise InputError("tax rate must be a fraction from 0 to 0.5 (pass 0.07 for 7 percent)")
    return rate


def _money_factor(mf: object) -> Decimal:
    value = _number(mf, "money factor")
    if value < 0:
        raise InputError("money factor must not be negative")
    if value >= MAX_MF:
        raise InputError(
            "money factor must be under 0.02; an APR-like number was probably passed "
            "(money factor = APR / 2400)"
        )
    return value


@_exact
def _payment(principal: Decimal, apr: Decimal, months: int) -> Decimal:
    """Unrounded amortized payment. A rate too small to matter counts as zero."""
    r = apr / 1200
    if r < Decimal("1e-30"):
        return principal / months
    return principal * r / (1 - (1 + r) ** -months)


def loan_payment(principal: float, apr: float, months: int) -> float:
    """Fixed-payment amortized loan payment (payment at end of each month), unrounded."""
    return float(
        _payment(
            _nonneg(principal, "principal"),
            _nonneg(apr, "APR", MAX_APR),
            _months(months),
        )
    )


@_exact
def loan_summary(principal: float, apr: float, months: int) -> dict:
    amount = _amount(principal, "principal")
    rate = _nonneg(apr, "APR", MAX_APR)
    months = _months(months)
    payment = _cents(_payment(amount, rate, months))
    total = payment * months
    out = {
        "principal": float(amount),
        "apr_pct": apr,
        "months": months,
        "monthly_payment": float(payment),
        "total_of_payments": float(total),
        "total_interest": float(total - amount),
    }
    if total < amount:
        out["note"] = (
            f"Rounded payments add up to {amount - total} less than the principal; "
            "a lender adjusts the final payment."
        )
    return out


def mf_to_apr(mf: float) -> float:
    return mf * 2400.0


def apr_to_mf(apr: float) -> float:
    return apr / 2400.0


@_exact
def lease_summary(
    msrp: float,
    selling_price: float,
    rebates: float = 0.0,
    residual_pct: float = 0.55,
    mf: float = 0.0,
    months: int = 36,
    down: float = 0.0,
    acq_fee: float = 0.0,
    tax_rate: float = 0.0,
    tax_upfront: bool = False,
    tax_down: bool | None = None,
) -> dict:
    """Simple lease computation.

    net_cap_cost = selling_price + acq_fee - rebates - down
    residual = msrp * residual_pct
    pre-tax monthly = (net_cap_cost - residual)/months + (net_cap_cost + residual)*mf
    tax_rate is a decimal (0.07 = 7%). With tax_upfront=True, tax is paid at signing
    on the capitalized amount instead of monthly on the payment.
    tax_down says whether the down payment (cap cost reduction) is taxed at signing.
    None means: not taxed with monthly tax, taxed with upfront tax. Lease tax rules
    vary by state.
    A down payment is not recommended: it is at risk if the car is totaled or stolen.
    """
    months = _months(months)
    msrp_d = _amount(msrp, "MSRP")
    if msrp_d == 0:
        raise InputError("MSRP must be more than 0")
    price = _amount(selling_price, "selling price")
    rebates_d = _amount(rebates, "rebates")
    down_d = _amount(down, "down payment")
    fee = _amount(acq_fee, "acquisition fee")
    rate = _tax_rate(tax_rate)
    factor = _money_factor(mf)
    pct = _number(residual_pct, "residual")
    if 1 < pct <= 100:
        raise InputError("residual must be a fraction from 0 to 1: pass 0.55, not 55")
    if not 0 <= pct <= 1:
        raise InputError("residual must be a fraction from 0 to 1")
    net_cap_cost = price + fee - rebates_d - down_d
    residual = _cents(msrp_d * pct)
    if residual > net_cap_cost:
        raise InputError(
            f"residual value {residual} is above the capitalized cost {net_cap_cost}; "
            "check the residual, price, rebates and down payment"
        )
    depreciation = (net_cap_cost - residual) / months
    rent_charge = (net_cap_cost + residual) * factor
    pre_tax = depreciation + rent_charge
    down_taxed = tax_upfront if tax_down is None else bool(tax_down)
    if tax_upfront:
        monthly = _cents(pre_tax)
        base = net_cap_cost + (down_d if down_taxed else 0)
        upfront_tax = _cents(base * rate)
        how = "Sales tax paid at signing on the capitalized amount"
    else:
        monthly = _cents(pre_tax * (1 + rate))
        upfront_tax = _cents(down_d * rate) if down_taxed else Decimal("0.00")
        how = "Sales tax paid on each monthly payment"
    monthly_tax = monthly - _cents(pre_tax)
    due_at_signing = down_d + monthly + upfront_tax
    total_outlay = due_at_signing + monthly * (months - 1)
    return {
        "msrp": float(msrp_d),
        "selling_price": float(price),
        "rebates": float(rebates_d),
        "down_payment_cap_reduction": float(down_d),
        "acquisition_fee": float(fee),
        "net_cap_cost": float(net_cap_cost),
        "residual_pct": residual_pct,
        "residual_value": float(residual),
        "money_factor": mf,
        "equivalent_apr_pct": round(mf_to_apr(float(factor)), 3),
        "months": months,
        "monthly_depreciation": float(_cents(depreciation)),
        "monthly_rent_charge": float(_cents(rent_charge)),
        "monthly_pre_tax": float(_cents(pre_tax)),
        "monthly_tax": float(monthly_tax),
        "monthly_payment": float(monthly),
        "upfront_tax": float(upfront_tax),
        "due_at_signing": float(due_at_signing),
        "total_outlay": float(total_outlay),
        "down_payment_taxed": down_taxed,
        "tax_assumption": (
            f"{how}; down payment {'taxed' if down_taxed else 'not taxed'}. "
            "Lease tax rules vary by state."
        ),
    }


@_exact
def trade_compare(
    trade_offer: float,
    outside_offer: float,
    tax_rate: float,
    vehicle_price: float | None = None,
) -> dict:
    """Compare a dealer's trade allowance (with trade-in sales-tax credit) to an
    outside cash offer. Assumes the state reduces the taxable price by the trade
    allowance, up to the price of the vehicle bought (when that price is given);
    this varies by state, and some states give no credit. tax_rate is a decimal."""
    trade = _amount(trade_offer, "trade offer")
    outside = _amount(outside_offer, "outside offer")
    rate = _tax_rate(tax_rate)
    price = None if vehicle_price is None else _amount(vehicle_price, "vehicle price")
    credited = trade if price is None else min(trade, price)
    tax_saving = _cents(credited * rate)
    dealer_effective = trade + tax_saving
    assumption = STATE_TRADE_NOTE
    if price is None:
        assumption += " No vehicle price given, so the credited allowance is not capped at it."
    else:
        assumption += " The credited allowance is capped at the vehicle price."
    return {
        "dealer_trade_offer": float(trade),
        "tax_rate": tax_rate,
        "tax_saving_from_trade": float(tax_saving),
        "dealer_effective_value": float(dealer_effective),
        "outside_cash_offer": float(outside),
        "difference_dealer_minus_outside": float(dealer_effective - outside),
        "better_option": "dealer_trade" if dealer_effective >= outside else "outside_sale",
        "vehicle_price": None if price is None else float(price),
        "allowance_used_for_tax_credit": float(credited),
        "tax_assumption": assumption,
    }


def _list_total(value: object, list_key: str, flags: list[str]) -> Decimal | None:
    """Sum of a list of {name, amount} items (a plain number is taken as the total).
    Returns None when the list has items but none of them has an amount."""
    if not isinstance(value, list):
        if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            return _amount(value, list_key)
        raise InputError(f"{list_key} must be a list of objects with a numeric amount")
    total = Decimal("0.00")
    counted = 0
    for index, item in enumerate(value, 1):
        if not isinstance(item, dict):
            raise InputError(f"{list_key} item {index} must be an object with a numeric amount")
        label = f"{list_key} item {index}"
        if item.get("name") is not None:
            label += f" ({json.dumps(str(item['name'])[:80])})"
        raw = item.get("amount")
        if raw is None:
            flags.append(f"{label}: amount is missing; not included in the total.")
            continue
        number = _number(raw, f"{label}: amount")
        if abs(number) > MAX_AMOUNT:
            raise InputError(f"{label}: amount is too large")
        number = _cents(number)
        if number < 0:
            flags.append(f"{label}: negative line item {number}.")
        total += number
        counted += 1
    return None if value and not counted else total


@_exact
def quote_check(quote: dict) -> dict:
    """Recompute OTD from structured quote components.

    otd = negotiated_vehicle_price + doc_fee + other_fees + add_ons
          + sales_tax + title_registration - rebates_total

    Accepts fields at top level or under line_items. other_fees may be a number or
    a list of {amount}. add_ons same. rebates may be a list of {amount} or a total.
    "matches" is true only when nothing is missing or flagged.
    """
    if not isinstance(quote, dict):
        raise InputError("the quote must be a JSON object")
    line = quote.get("line_items")
    if line is None:
        line = {}
    if not isinstance(line, dict):
        raise InputError("line_items must be a JSON object")
    flags: list[str] = []

    def first(container: dict, keys: tuple[str, ...]) -> Decimal | None:
        for k in keys:
            if container.get(k) is not None:
                return _amount(container[k], k)
        return None

    def get_total(number_keys: tuple[str, ...], list_key: str, name: str) -> Decimal | None:
        """The amount to use: a stated total, else the sum of the list."""
        used = stated_total = list_sum = None
        for container in (line, quote):
            total = first(container, number_keys)
            items = container.get(list_key)
            subtotal = None
            if items is not None and list_sum is None:
                subtotal = _list_total(items, list_key, flags)
                # An empty doc fee list states nothing.
                if list_key == "doc_fees" and items == []:
                    subtotal = None
                list_sum = subtotal
            if stated_total is None:
                stated_total = total
            if used is None:
                used = total if total is not None else subtotal
        if stated_total is not None and list_sum is not None:
            if abs(stated_total - list_sum) > MONEY_TOLERANCE:
                flags.append(f"{name} {stated_total} differs from the {list_key} list sum {list_sum}.")
        return used

    price = None
    for container in (line, quote):
        price = first(container, ("negotiated_vehicle_price", "vehicle_price", "selling_price", "negotiated_price"))
        if price is not None:
            break

    doc_fee = get_total(("doc_fee",), "doc_fees", "doc_fee")
    other_fees = get_total(("other_fees_total",), "other_fees", "other_fees_total")
    add_ons = get_total(("add_ons_total",), "add_ons", "add_ons_total")
    rebates = get_total(("rebates_total",), "rebates", "rebates_total")
    sales_tax = get_total(("sales_tax", "tax"), "taxes", "sales_tax")
    title_reg = get_total(
        ("title_registration", "title_reg", "title_reg_total"), "title_registration_fees", "title_registration"
    )

    # Every stated out-the-door figure; the first one found is the primary one.
    stated: list[tuple[str, Decimal]] = []
    for prefix, container in (("", quote), ("line_items.", line)):
        for k in ("stated_otd", "dealer_stated_otd", "otd", "out_the_door"):
            if container.get(k) is not None:
                stated.append((prefix + k, _amount(container[k], prefix + k)))
    for name, value in stated[1:]:
        if abs(value - stated[0][1]) > MONEY_TOLERANCE:
            flags.append(f"{stated[0][0]} {stated[0][1]} differs from {name} {value}.")

    missing = [
        name
        for name, value in (
            ("negotiated_vehicle_price", price),
            ("sales_tax", sales_tax),
            ("title_registration", title_reg),
            ("doc_fee", doc_fee),
        )
        if value is None
    ]

    if price is None:
        return {
            "ok": False,
            "error": "missing negotiated_vehicle_price",
            "missing_fields": missing,
            "flags": flags,
        }

    zero = Decimal("0.00")
    other_fees, add_ons, rebates, sales_tax, title_reg = (
        zero if v is None else v for v in (other_fees, add_ons, rebates, sales_tax, title_reg)
    )
    computed = price + (zero if doc_fee is None else doc_fee) + other_fees + add_ons + sales_tax + title_reg - rebates
    if computed < 0:
        flags.append(f"computed_otd {computed} is negative.")
    out = {
        "ok": True,
        "negotiated_vehicle_price": float(price),
        "doc_fee": None if doc_fee is None else float(doc_fee),
        "other_fees": float(other_fees),
        "add_ons": float(add_ons),
        "sales_tax": float(sales_tax),
        "title_registration": float(title_reg),
        "rebates": float(rebates),
        "computed_otd": float(computed),
        "missing_fields": missing,
        "notes": [],
        "flags": flags,
    }
    if missing:
        out["notes"].append("Quote is incomplete; do not treat computed_otd as final.")
    if not stated:
        out["notes"].append("No stated OTD in file to compare.")
    else:
        primary = stated[0][1]
        wrong = [(n, v) for n, v in stated if abs(v - computed) > MONEY_TOLERANCE]
        for name, value in wrong:
            flags.append(f"{name} {value} differs from computed_otd {computed}.")
        out["dealer_stated_otd"] = float(primary)
        out["delta_stated_minus_computed"] = float(primary - computed)
        out["matches"] = not flags and not missing
        if wrong:
            out["notes"].append("Mismatch between stated OTD and recomputed sum; demand corrected itemization.")
    if flags:
        out["notes"].append("Resolve every entry in flags before relying on this quote.")
    return out


# ----------------------------- CLI -----------------------------

def _print_json(obj: dict) -> None:
    print(json.dumps(obj, indent=2))


def _warn_fraction_apr(apr: float) -> None:
    if 0 < apr < 1:
        print(f"Warning: APR {apr} was read as {apr} percent.", file=sys.stderr)


def _cmd_loan(args: argparse.Namespace) -> int:
    out = loan_summary(args.principal, args.apr, args.months)
    _warn_fraction_apr(args.apr)
    _print_json(out)
    return 0


def _cmd_lease(args: argparse.Namespace) -> int:
    out = lease_summary(
        msrp=args.msrp,
        selling_price=args.selling_price,
        rebates=args.rebates,
        residual_pct=args.residual_pct,
        mf=args.mf,
        months=args.months,
        down=args.down,
        acq_fee=args.acq_fee,
        tax_rate=args.tax_rate,
        tax_upfront=args.tax_upfront,
        tax_down=args.tax_down,
    )
    _print_json(out)
    return 0


def _cmd_mf(args: argparse.Namespace) -> int:
    if args.mf is None and args.apr is None:
        print("Provide --mf or --apr", file=sys.stderr)
        return 2
    out = {}
    if args.mf is not None:
        _money_factor(args.mf)
        out["money_factor"] = args.mf
        out["equivalent_apr_pct"] = round(mf_to_apr(args.mf), 4)
    if args.apr is not None:
        _nonneg(args.apr, "APR", MAX_APR)
        _warn_fraction_apr(args.apr)
        out["apr_pct"] = args.apr
        out["equivalent_money_factor"] = round(apr_to_mf(args.apr), 6)
    _print_json(out)
    return 0


def _cmd_trade(args: argparse.Namespace) -> int:
    out = trade_compare(args.trade_offer, args.outside_offer, args.tax_rate, args.vehicle_price)
    _print_json(out)
    return 0


def _cmd_quote(args: argparse.Namespace) -> int:
    try:
        quote = json.loads(Path(args.file).read_text(encoding="utf-8"), parse_float=Decimal)
    except UnicodeDecodeError:
        print("Cannot read quote file: it is not UTF-8 text.", file=sys.stderr)
        return 2
    except (OSError, ValueError, ArithmeticError, RecursionError) as exc:
        print(f"Cannot read quote file: {exc}", file=sys.stderr)
        return 2
    out = quote_check(quote)
    _print_json(out)
    return 0 if out.get("ok") else 1


@_exact
def _reference_payment(principal: Decimal, apr: Decimal, months: int) -> Decimal:
    """Self-test reference: principal over the sum of the monthly discount factors."""
    with localcontext(Context(prec=120)):
        step = 1 / (1 + apr / Decimal(1200))
        factor, total = Decimal(1), Decimal(0)
        for _ in range(months):
            factor *= step
            total += factor
        return (principal / total).quantize(CENT, ROUND_HALF_UP)


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def selftest() -> int:
    count = 0
    failures: list[str] = []

    def check(condition: bool, label: object) -> None:
        nonlocal count
        count += 1
        if not condition:
            failures.append(str(label))

    def rejects(argv: list[str], text: str) -> None:
        code, out, err = _run_cli(argv)
        check(code == 2 and text in err and "Traceback" not in err and not out, (argv, code, err))

    # Loan.
    check(loan_payment(10000, 0, 10) == 1000, "0% payment")
    s = loan_summary(40000, 6.36, 60)
    check(s["monthly_payment"] == float(_reference_payment(Decimal(40000), Decimal("6.36"), 60)), s)
    cents = Decimal(repr(s["monthly_payment"])) * 60
    check(Decimal(repr(s["total_of_payments"])) == cents, s)
    check(Decimal(repr(s["total_interest"])) == cents - 40000, s)
    check(loan_summary(100.01, 0, 2)["monthly_payment"] == 50.01, "half cent, zero APR")
    check(loan_summary(1, 6, 1)["monthly_payment"] == 1.01, "half cent, with interest")
    check("note" in loan_summary(10000, 0, 3), "rounding note")
    for apr in ("0", "1e6", "1e-13", "1e-16", "1e-300"):
        code, out, err = _run_cli(["loan", "--principal", "40000", "--apr", apr, "--months", "60"])
        check(code == 0, (apr, code, err))
    check(loan_summary(40000, 1e-13, 60)["monthly_payment"] == 666.67, "tiny APR")
    check(_run_cli(["loan", "--principal", "1e12", "--apr", "1e6", "--months", "1200"])[0] == 0, "upper limits")
    code, out, err = _run_cli(["loan", "--principal", "40000", "--apr", "0.0636", "--months", "60"])
    check(code == 0 and "read as 0.0636 percent" in err and json.loads(out)["apr_pct"] == 0.0636, err)
    check(_run_cli(["loan", "--principal", "40000", "--apr", "6.36", "--months", "60"])[2] == "", "no warning")
    rng = random.Random(20000)
    differences = []
    for _ in range(2000):
        principal = Decimal(rng.randint(100_000, 15_000_000)) / 100
        apr = Decimal(rng.randint(0, 2500)) / 100
        months = rng.randint(12, 96)
        got = loan_summary(float(principal), float(apr), months)["monthly_payment"]
        if Decimal(repr(got)) != _reference_payment(principal, apr, months):
            differences.append((principal, apr, months, got))
    check(not differences, differences[:5])

    # Input validation.
    loan = ["loan", "--principal", "40000", "--apr", "6", "--months", "60"]
    lease = ["lease", "--msrp", "50000", "--selling-price", "46000", "--residual-pct", "0.55", "--mf", "0.00125"]
    trade = ["trade", "--trade-offer", "19500", "--outside-offer", "20000", "--tax-rate", "0.08"]
    rejects(lease + ["--residual-pct", "55"], "pass 0.55, not 55")
    rejects(lease + ["--residual-pct", "101"], "fraction from 0 to 1")
    rejects(lease + ["--residual-pct", "-0.1"], "fraction from 0 to 1")
    rejects(lease + ["--mf", "0.02"], "APR-like")
    rejects(["mf", "--mf", "6.36"], "APR-like")
    rejects(lease + ["--tax-rate", "0.51"], "tax rate")
    rejects(trade + ["--tax-rate", "8"], "tax rate")
    rejects(loan + ["--months", "0"], "months")
    rejects(lease + ["--months", "0"], "months")
    rejects(loan + ["--months", "100000000"], "months")
    rejects(loan + ["--apr", "1e300"], "too large")
    rejects(loan + ["--principal", "1e308"], "too large")
    for bad in ("nan", "inf"):
        rejects(loan + ["--principal", bad], "finite")
        rejects(loan + ["--apr", bad], "finite")
        rejects(lease + ["--msrp", bad], "finite")
        rejects(lease + ["--tax-rate", bad], "finite")
        rejects(trade + ["--outside-offer", bad], "finite")
        rejects(["mf", "--apr", bad], "finite")
    rejects(loan + ["--principal", "-1"], "negative")
    rejects(loan + ["--apr", "-1"], "negative")
    for option in ("--selling-price", "--rebates", "--down", "--acq-fee"):
        rejects(lease + [option, "-1"], "negative")
    rejects(trade + ["--trade-offer", "-1"], "negative")
    rejects(trade + ["--vehicle-price", "-1"], "negative")
    rejects(lease + ["--selling-price", "20000"], "above the capitalized cost")

    # Money factor conversion.
    check(abs(mf_to_apr(0.0025) - 6.0) < 1e-9, "mf to apr")
    check(abs(apr_to_mf(6.0) - 0.0025) < 1e-12, "apr to mf")

    # Lease: zero MF => payment = depreciation only.
    l1 = lease_summary(msrp=50000, selling_price=40000, residual_pct=0.5, mf=0.0, months=36)
    check(l1["monthly_pre_tax"] == 416.67, l1)
    l2 = lease_summary(msrp=50000, selling_price=40000, rebates=1000, residual_pct=0.5, mf=0.001, acq_fee=500)
    check((l2["net_cap_cost"], l2["residual_value"], l2["monthly_pre_tax"]) == (39500, 25000, 467.28), l2)
    # The lease example in the module docstring.
    example = ("lease --msrp 50000 --selling-price 46000 --rebates 1500 --residual-pct 0.55 "
               "--mf 0.00125 --months 36 --down 0 --acq-fee 695 --tax-rate 0.07").split()
    code, out, err = _run_cli(example)
    ex = json.loads(out) if code == 0 else {}
    expected = {"net_cap_cost": 45195, "residual_value": 27500, "monthly_pre_tax": 582.4,
                "monthly_tax": 40.76, "monthly_payment": 623.16, "due_at_signing": 623.16,
                "total_outlay": 22433.76}
    check(all(ex.get(k) == v for k, v in expected.items()), (ex, err))
    check("varies" not in err and "vary by state" in ex.get("tax_assumption", ""), ex)
    base = dict(msrp=50000, selling_price=46000, residual_pct=0.55, mf=0.00125, down=2000, tax_rate=0.07)
    monthly = lease_summary(**base)
    taxed = lease_summary(**base, tax_down=True)
    check(monthly["upfront_tax"] == 0 and not monthly["down_payment_taxed"], monthly)
    check(taxed["upfront_tax"] == 140 and taxed["down_payment_taxed"], taxed)
    check(taxed["monthly_payment"] == monthly["monthly_payment"], taxed)
    upfront = lease_summary(**base, tax_upfront=True)
    untaxed = lease_summary(**base, tax_upfront=True, tax_down=False)
    check(upfront["upfront_tax"] == 3220 and upfront["down_payment_taxed"], upfront)
    check(untaxed["upfront_tax"] == 3080 and "not taxed" in untaxed["tax_assumption"], untaxed)
    for flag, value in (("--tax-down", True), ("--no-tax-down", False)):
        code, out, err = _run_cli(lease + [flag])
        check(code == 0 and json.loads(out)["down_payment_taxed"] is value, (flag, err))

    # Trade: 19500 at 8% tax = 21060 effective vs 20000 outside => dealer better by 1060.
    t = trade_compare(19500, 20000, 0.08)
    check(t["better_option"] == "dealer_trade" and t["difference_dealer_minus_outside"] == 1060, t)
    check("some states give no credit" in t["tax_assumption"] and "not capped" in t["tax_assumption"], t)
    t2 = trade_compare(19500, 20000, 0.08, vehicle_price=15000)
    check(t2["allowance_used_for_tax_credit"] == 15000 and t2["tax_saving_from_trade"] == 1200, t2)
    check(t2["dealer_effective_value"] == 20700 and "varies by state" in t2["tax_assumption"], t2)
    check(_run_cli(trade + ["--vehicle-price", "40000"])[0] == 0, "trade with price")

    # Quote check.
    def quote(**changes: object) -> dict:
        items = {
            "negotiated_vehicle_price": 40000,
            "doc_fee": 599,
            "other_fees": [{"name": "electronic filing", "amount": 45.0}],
            "add_ons": [],
            "rebates_total": 2000,
            "sales_tax": 2400,
            "title_registration": 350,
        }
        items.update(changes)
        return {"line_items": items, "stated_otd": 41394.0}

    # 40000 + 599 + 45 + 0 + 2400 + 350 - 2000 = 41394
    r = quote_check(quote())
    check(r["ok"] and r["computed_otd"] == 41394 and r["matches"] is True and not r["flags"], r)
    q = quote()
    q["stated_otd"] = 41500.0
    r = quote_check(q)
    check(r["matches"] is False and r["delta_stated_minus_computed"] == 106, r)
    check("41500.00" in r["flags"][0] and "41394.00" in r["flags"][0], r)
    for stated, expected_match in ((41394.01, True), (41393.99, True), (41394.02, False), (41393.98, False),
                                   (41394.005, True), (41394.015, False)):
        q["stated_otd"] = stated
        check(quote_check(q)["matches"] is expected_match, ("one cent", stated))
    r = quote_check(quote(dealer_stated_otd=41400))
    check(r["matches"] is False and any("41394.00 differs from line_items.dealer_stated_otd 41400.00" in f
                                        for f in r["flags"]), r)
    r = quote_check(quote(add_ons=[{"name": "tint"}]))
    check(r["matches"] is False and "amount is missing" in r["flags"][0], r)
    r = quote_check(quote(add_ons=[{"name": "credit", "amount": -100}]))
    check(r["matches"] is False and "negative line item" in r["flags"][0] and r["add_ons"] == -100, r)
    r = quote_check(quote(doc_fees=[{"amount": 599}]))
    check(r["matches"] is True, r)
    r = quote_check(quote(doc_fees=[{"amount": 599}, {"amount": 100}]))
    check(r["matches"] is False and "599.00" in r["flags"][0] and "699.00" in r["flags"][0], r)
    r = quote_check(quote(doc_fee=None, doc_fees=[{"amount": 599}]))
    check(r["matches"] is True and r["doc_fee"] == 599, r)
    for missing in (quote(doc_fee=None), quote()):
        if missing["line_items"]["doc_fee"] is not None:
            del missing["line_items"]["doc_fee"]
        r = quote_check(missing)
        check("doc_fee" in r["missing_fields"] and r["doc_fee"] is None and r["matches"] is False, r)
    q = quote(doc_fee=0)
    q["stated_otd"] = 40795
    r = quote_check(q)
    check(r["doc_fee"] == 0 and "doc_fee" not in r["missing_fields"] and r["matches"] is True, r)
    r = quote_check(quote(rebates=[{"amount": 1000}, {"amount": 500}]))
    check(r["matches"] is False and "2000.00" in r["flags"][0] and "1500.00" in r["flags"][0], r)
    r = quote_check(quote(rebates=[{"amount": 1000}, {"amount": 1000}]))
    check(r["matches"] is True, r)
    r = quote_check({"line_items": {"doc_fee": 1}})
    check(r["ok"] is False and "negotiated_vehicle_price" in r["missing_fields"], r)

    # Quote files.
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "quote.json"
        argv = ["quote", "--file", str(path)]

        def write(data: object) -> None:
            path.write_text(json.dumps(data), encoding="utf-8")

        write(quote(add_ons=[{"name": "Protection \u00e9", "amount": 0}]))
        code, out, err = _run_cli(argv + ["--json"])
        check(code == 0 and json.loads(out)["matches"] is True, err)
        for data in ([1], "text", 5, None):
            write(data)
            rejects(argv, "JSON object")
        write(quote(add_ons=[{"name": "Paint seal", "amount": "1,299"}]))
        rejects(argv, "Paint seal")
        write(quote(add_ons=["tint"]))
        rejects(argv, "must be an object")
        write(quote(add_ons={"amount": 1}))
        rejects(argv, "add_ons")
        write(quote(doc_fee="599"))
        rejects(argv, "doc_fee must be a number")
        write(quote(sales_tax=-1))
        rejects(argv, "negative")
        write({"line_items": [1]})
        rejects(argv, "line_items")
        for text in ('{"stated_otd": NaN}', '{"stated_otd": Infinity}', '{"stated_otd": 1e400}',
                     '{"stated_otd": 1e9999999999999999999}', "{", "[" * 100000):
            path.write_text(text, encoding="utf-8")
            code, out, err = _run_cli(argv)
            check(code == 2 and err and not out, (text[:40], code, err))
        path.write_bytes(b'{"dealer": "\xff\xfe"}')
        rejects(argv, "not UTF-8")
        rejects(["quote", "--file", folder], "Cannot read")

    if failures:
        for label in failures:
            print(f"FAIL: {label}", file=sys.stderr)
        print(f"selftest FAILED: {len(failures)} of {count} checks", file=sys.stderr)
        return 1
    print(f"selftest ok ({count} checks)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--selftest", action="store_true", help="run built-in tests and exit")
    sub = p.add_subparsers(dest="cmd")

    lp = sub.add_parser("loan", help="amortized loan payment")
    lp.add_argument("--principal", type=float, required=True)
    lp.add_argument("--apr", type=float, required=True, help="annual percentage rate, e.g. 6.36")
    lp.add_argument("--months", type=int, required=True)
    lp.set_defaults(func=_cmd_loan)

    ls = sub.add_parser("lease", help="lease payment and total outlay")
    ls.add_argument("--msrp", type=float, required=True)
    ls.add_argument("--selling-price", type=float, required=True)
    ls.add_argument("--rebates", type=float, default=0.0)
    ls.add_argument("--residual-pct", type=float, required=True, help="fraction of MSRP from 0 to 1, e.g. 0.55")
    ls.add_argument("--mf", type=float, required=True, help="money factor under 0.02, e.g. 0.00125")
    ls.add_argument("--months", type=int, default=36)
    ls.add_argument("--down", type=float, default=0.0, help="cap cost reduction (cash down); 0 recommended")
    ls.add_argument("--acq-fee", type=float, default=0.0)
    ls.add_argument("--tax-rate", type=float, default=0.0, help="decimal sales tax rate, e.g. 0.07")
    ls.add_argument("--tax-upfront", action="store_true", help="state taxes full price upfront instead of monthly on payment")
    ls.add_argument(
        "--tax-down", action=argparse.BooleanOptionalAction, default=None,
        help="tax the down payment at signing (default: only with --tax-upfront); rules vary by state",
    )
    ls.set_defaults(func=_cmd_lease)

    mf = sub.add_parser("mf", help="convert money factor <-> APR")
    mf.add_argument("--mf", type=float)
    mf.add_argument("--apr", type=float)
    mf.set_defaults(func=_cmd_mf)

    tr = sub.add_parser("trade", help="dealer trade (with tax credit) vs outside offer")
    tr.add_argument("--trade-offer", type=float, required=True)
    tr.add_argument("--outside-offer", type=float, required=True)
    tr.add_argument("--tax-rate", type=float, required=True, help="decimal, e.g. 0.08")
    tr.add_argument("--vehicle-price", type=float, help="price of the car bought; caps the tax credit, e.g. 40000")
    tr.set_defaults(func=_cmd_trade)

    qp = sub.add_parser("quote", help="recompute OTD from JSON quote")
    qp.add_argument("--file", required=True)
    qp.add_argument("--json", action="store_true", help="accepted for compatibility; output is always JSON")
    qp.set_defaults(func=_cmd_quote)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.selftest:
        return selftest()
    if not getattr(args, "func", None):
        build_parser().print_help()
        return 2
    try:
        return args.func(args)
    except InputError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
