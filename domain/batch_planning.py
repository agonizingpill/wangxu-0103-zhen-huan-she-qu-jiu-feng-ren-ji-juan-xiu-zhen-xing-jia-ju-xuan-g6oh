"""Station-wide kit allocation across several donor machines.

Planning never touches physical stock. It records, per machine, either the kit
that the shared inventory can still cover or the concrete reason it cannot be
completed. The objective is lexicographic: maximise the number of complete kits
first, then honour each machine's signed shortlist position. A reservation batch
is converted into real per-machine reservations in one write transaction, so
concurrent batches can never split the same bins between them.
"""
from json import dumps, loads

from runtime.errors import BusinessError

from domain import compatibility, donor_bench, kit_ranking, part_store, repair_transfer, repair_types as data

FITTED, UNFIT, SKIPPED = "fitted", "unfit", "skipped"


def _entry(conn, body, seen, station):
    """Validate one {machine, recommendation} pair and bind it to one station."""
    data.shape(body, {"machine", "recommendation"})
    machine_code = data.token(body["machine"], "machine")
    recommendation = data.token(body["recommendation"], "recommendation")
    if machine_code in seen:
        raise BusinessError("A donor machine can appear only once in a batch", 422)
    seen.add(machine_code)
    unit = donor_bench.machine(conn, machine_code)
    if unit["station"] != station:
        raise BusinessError("Batch planning covers machines from one repair station", 422)
    note = kit_ranking.get(conn, recommendation)
    if note["machine"] != machine_code:
        raise BusinessError("Recommendation was recorded for another donor machine", 422)
    return unit, note


def _stale_reason(conn, note):
    try:
        kit_ranking.current_request(conn, note)
    except BusinessError as rejected:
        return rejected.code
    return None


def _shortlist(conn, note):
    """Kit rows in the order the signed recommendation ranked them."""
    rows = conn.execute(
        "SELECT kit FROM recommended_kits WHERE recommendation=? ORDER BY position", (note["code"],)
    ).fetchall()
    return [compatibility.kit(conn, row["kit"]) for row in rows]


def _witnessed_kit(conn, recommendation):
    """A bench signature freezes the exact kit the fitter physically tried.

    bench_receipts enforces one receipt per (recommendation, kit), so a machine
    cannot hold two signatures for the same shortlist.
    """
    row = conn.execute(
        "SELECT kit,ref FROM bench_receipts WHERE recommendation=? ORDER BY ref LIMIT 1", (recommendation,),
    ).fetchone()
    if row is None:
        return None
    return compatibility.kit(conn, row["kit"]), row["ref"]


def _build_rows(conn, station, entries):
    """Annotate every requested machine before any optimisation runs."""
    inventory = part_store.free_counts(conn, station)
    rows = []
    for unit, note in entries:
        machine_code = unit["code"]
        row = {"machine": machine_code, "recommendation": note["code"], "kit": None,
               "bench_ticket": None, "required": None, "options": [], "blocker": None}
        if unit["status"] != "ready":
            row["blocker"] = ("machine_unavailable", {"status": unit["status"]})
            rows.append(row)
            continue
        stale = _stale_reason(conn, note)
        if stale is not None:
            row["blocker"] = (stale, None)
            rows.append(row)
            continue
        witness = _witnessed_kit(conn, note["code"])
        if witness is not None:
            kit, ticket = witness
            required = part_store.required(kit)
            row["bench_ticket"] = ticket
            row["kit"] = kit["code"]
            row["required"] = required
            shortage = part_store.deficits(inventory, required)
            if shortage:
                row["blocker"] = ("stock_shortage", [{"kit": kit["code"], "shortfall": shortage}])
            rows.append(row)
            continue
        options = []
        for position, kit in enumerate(_shortlist(conn, note), 1):
            required = part_store.required(kit)
            options.append({"position": position, "kit": kit["code"], "required": required,
                            "shortfall": part_store.deficits(inventory, required)})
        row["options"] = options
        if not options:
            row["blocker"] = ("no_eligible_kit", None)
        rows.append(row)
    return rows, inventory


def _search(rows, inventory):
    """Backtrack over flexible machines to maximise complete allocations.

    Blocked or signature-fixed machines consume stock before the search. Flexible
    machines are explored most-constrained-first; every kit stays in shortlist
    order so an equal count of complete kits resolves toward the better rank.
    """
    remaining = dict(inventory)
    flexible = []
    for row in rows:
        if row["blocker"] is not None:
            continue
        if row["kit"] is not None:
            # A signature-fixed kit that the shared stock cannot cover must not
            # drive remaining inventory negative and over-commit other machines.
            shortage = {
                sku: units - remaining.get(sku, 0)
                for sku, units in row["required"].items() if units > remaining.get(sku, 0)
            }
            if shortage:
                row["blocker"] = ("stock_shortage", [{"kit": row["kit"], "shortfall": shortage}])
                continue
            for sku, units in row["required"].items():
                remaining[sku] = remaining.get(sku, 0) - units
        else:
            flexible.append(row)

    choices_by_machine = {}
    ordered = []
    for row in flexible:
        choices = [option for option in row["options"] if not option["shortfall"]]
        choices_by_machine[row["machine"]] = choices
        ordered.append(row)
    ordered.sort(key=lambda item: (len(choices_by_machine[item["machine"]]), item["machine"]))

    best = {"count": -1, "rank": None, "picked": {}}

    def fits(required, stock):
        return all(stock.get(sku, 0) >= units for sku, units in required.items())

    def visit(index, stock, chosen):
        possible = len(chosen) + len(ordered) - index
        if possible < best["count"]:
            return
        if index == len(ordered):
            count = len(chosen)
            rank = tuple(
                next(option["position"] for option in choices_by_machine[machine]
                     if option["kit"] == chosen[machine])
                for machine in (row["machine"] for row in ordered) if machine in chosen
            )
            if count > best["count"] or (count == best["count"] and (best["rank"] is None or rank < best["rank"])):
                best["count"] = count
                best["rank"] = rank
                best["picked"] = dict(chosen)
            return
        row = ordered[index]
        visit(index + 1, stock, chosen)
        for option in choices_by_machine[row["machine"]]:
            if not fits(option["required"], stock):
                continue
            next_stock = dict(stock)
            for sku, units in option["required"].items():
                next_stock[sku] -= units
            chosen[row["machine"]] = option["kit"]
            visit(index + 1, next_stock, chosen)
            del chosen[row["machine"]]

    visit(0, remaining, {})
    return best


def plan(conn, body, role):
    data.shape(body, {"batch", "station", "machines"})
    key = data.token(body["batch"], "batch")
    station = data.token(body["station"], "station")
    donor_bench.workstation(conn, station)
    machines = body["machines"]
    if not isinstance(machines, list) or not 1 <= len(machines) <= 100:
        raise BusinessError("A batch needs between one and one hundred machines", 422)
    seen = set()
    entries = [_entry(conn, item, seen, station) for item in machines]

    rows, inventory = _build_rows(conn, station, entries)
    best = _search(rows, inventory)
    picked = best["picked"]

    persisted = []
    for row in rows:
        machine_code = row["machine"]
        if row["blocker"] is not None:
            reason, detail = row["blocker"]
            state = SKIPPED if reason in {"stale_guide", "stale_measurement", "machine_unavailable"} else UNFIT
            persisted.append((key, machine_code, row["recommendation"], state, None, row["bench_ticket"], None,
                              reason, None if detail is None else _json(detail)))
        elif row["kit"] is not None:
            persisted.append((key, machine_code, row["recommendation"], FITTED, row["kit"],
                              row["bench_ticket"], None, None, None))
        elif machine_code in picked:
            kit_code = picked[machine_code]
            persisted.append((key, machine_code, row["recommendation"], FITTED, kit_code, None, None, None, None))
        else:
            if not row["options"]:
                persisted.append((key, machine_code, row["recommendation"], UNFIT, None, None, None,
                                  "no_eligible_kit", None))
                continue
            blocked = [{"kit": option["kit"], "shortfall": option["shortfall"]}
                       for option in row["options"] if option["shortfall"]]
            persisted.append((key, machine_code, row["recommendation"], UNFIT, None, None, None,
                              "stock_shortage", _json(blocked)))

    conn.execute("INSERT INTO reservation_batches VALUES(?,?,?, 'drafted',?)",
                 (key, station, len(machines), role))
    conn.executemany(
        "INSERT INTO batch_plan_rows(batch,machine,recommendation,fit_state,assigned_kit,bench_ticket,"
        "reservation_ref,reason,detail) VALUES(?,?,?,?,?,?,?,?,?)", persisted,
    )
    return note_payload(conn, key)


def _json(value):
    return dumps(value, sort_keys=True, separators=(",", ":"))


def _batch(conn, key):
    row = conn.execute("SELECT * FROM reservation_batches WHERE ref=?", (key,)).fetchone()
    if row is None:
        raise BusinessError("Batch allocation plan not recorded", 404)
    return row


def _plan_rows(conn, key):
    return conn.execute("SELECT * FROM batch_plan_rows WHERE batch=? ORDER BY machine", (key,)).fetchall()


def reserve(conn, body, role):
    """Freeze every fitted kit together; any single failure rolls the batch back."""
    data.shape(body, {"batch", "reservations"})
    key = data.token(body["batch"], "batch")
    batch = _batch(conn, key)
    # A delivery timeout can arrive after the batch was fully reserved. Replaying
    # the same request must return the existing allocation rather than creating a
    # second set of reservations or consuming more stock.
    if batch["state"] == "reserved":
        existing = _plan_rows(conn, key)
        recorded = {row["machine"]: row["reservation_ref"] for row in existing if row["reservation_ref"]}
        asked = {}
        for item in body["reservations"]:
            if isinstance(item, dict) and {"machine", "reservation"} <= set(item):
                asked[item["machine"]] = item["reservation"]
        if asked == recorded:
            return note_payload(conn, key)
        raise BusinessError("This batch was already converted into reservations")
    if batch["state"] != "drafted":
        raise BusinessError("This batch cannot be reserved from its current state")
    wanted = body["reservations"]
    if not isinstance(wanted, list) or not 1 <= len(wanted) <= 100:
        raise BusinessError("Name a reservation ref for every fitted machine", 422)
    rows = _plan_rows(conn, key)
    fitted = [row for row in rows if row["fit_state"] == FITTED]
    if len(wanted) != len(fitted):
        raise BusinessError("Reserve exactly the machines the plan fitted as a complete group", 422)

    requested = {}
    refs = set()
    for item in wanted:
        data.shape(item, {"machine", "reservation"})
        machine_code = data.token(item["machine"], "machine")
        reservation_ref = data.token(item["reservation"], "reservation")
        if reservation_ref in refs:
            raise BusinessError("Reservation references inside a batch must be distinct", 422)
        refs.add(reservation_ref)
        requested[machine_code] = reservation_ref
    if set(requested) != {row["machine"] for row in fitted}:
        raise BusinessError("Reservation list does not match the fitted machines of this batch", 422)

    # Revalidate against the live guide, measurements, witness and stock under the
    # write lock. BEGIN IMMEDIATE serialises concurrent batches so the same bins
    # cannot be promised twice. A signature may be added after the plan was drawn;
    # it is accepted only when its kit still matches the planned allocation.
    tickets = {}
    for plan_row in fitted:
        note = kit_ranking.get(conn, plan_row["recommendation"])
        kit_ranking.current_request(conn, note)
        unit = donor_bench.machine(conn, plan_row["machine"])
        if unit["status"] != "ready":
            raise BusinessError(f"{unit['code']} is no longer waiting for a repair kit")
        witness_row = conn.execute(
            "SELECT * FROM bench_receipts WHERE recommendation=? ORDER BY ref LIMIT 1",
            (plan_row["recommendation"],),
        ).fetchone()
        if witness_row is None:
            raise BusinessError(f"{unit['code']} needs a witnessed fit signature before stock is reserved")
        if witness_row["kit"] != plan_row["assigned_kit"]:
            raise BusinessError(
                f"{unit['code']} was signed for {witness_row['kit']}, but the plan assigned {plan_row['assigned_kit']}"
            )
        held = conn.execute(
            "SELECT 1 FROM kit_reservations WHERE bench_ticket=? AND phase='held'", (witness_row["ref"],),
        ).fetchone()
        if held is not None:
            raise BusinessError(f"{unit['code']} already has a held reservation")
        tickets[plan_row["machine"]] = witness_row["ref"]

    created = []
    for plan_row in fitted:
        reservation_ref = requested[plan_row["machine"]]
        repair_transfer.open_reservation(
            conn, {"reservation": reservation_ref, "bench_ticket": tickets[plan_row["machine"]]}, role,
        )
        created.append((reservation_ref, plan_row["machine"]))

    conn.execute("UPDATE reservation_batches SET state='reserved' WHERE ref=?", (key,))
    for reservation_ref, machine_code in created:
        conn.execute(
            "UPDATE batch_plan_rows SET reservation_ref=?, bench_ticket=? WHERE batch=? AND machine=?",
            (reservation_ref, tickets[machine_code], key, machine_code),
        )
    return note_payload(conn, key)


def note_payload(conn, key):
    batch = _batch(conn, key)
    machines = []
    for plan_row in _plan_rows(conn, key):
        item = {
            "machine": plan_row["machine"], "recommendation": plan_row["recommendation"],
            "fit_state": plan_row["fit_state"], "assigned_kit": plan_row["assigned_kit"],
            "bench_ticket": plan_row["bench_ticket"], "reservation": plan_row["reservation_ref"],
            "reason": plan_row["reason"], "detail": _load(plan_row["detail"]),
            "picks": None, "handoff": None,
        }
        if plan_row["reservation_ref"] is not None:
            item["picks"] = part_store.list_picks(conn, plan_row["reservation_ref"])
            handoff = conn.execute(
                "SELECT * FROM repair_handoffs WHERE reservation=?", (plan_row["reservation_ref"],),
            ).fetchone()
            item["handoff"] = dict(handoff) if handoff else None
        machines.append(item)
    fitted_count = sum(1 for item in machines if item["fit_state"] == FITTED)
    return {"batch": dict(batch), "fitted_count": fitted_count,
            "unfit_count": sum(1 for item in machines if item["fit_state"] == UNFIT),
            "skipped_count": sum(1 for item in machines if item["fit_state"] == SKIPPED),
            "machines": machines}


def _load(raw):
    if raw is None:
        return None
    return loads(raw)


def inspect(conn, body, _role):
    data.shape(body, {"batch"})
    return note_payload(conn, data.token(body["batch"], "batch"))
