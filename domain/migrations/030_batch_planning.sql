-- Station-wide batch allocation plans. A plan is an advisory snapshot: it never
-- consumes stock. reserve-batch turns the fitted rows into real reservations in
-- one transaction, so a batch either freezes every complete kit or none of them.
CREATE TABLE reservation_batches (
    ref TEXT PRIMARY KEY,
    station TEXT NOT NULL REFERENCES repair_stations(code),
    target_count INTEGER NOT NULL CHECK(target_count > 0),
    state TEXT NOT NULL CHECK(state IN ('drafted', 'reserved')),
    created_by TEXT NOT NULL
);
CREATE TABLE batch_plan_rows (
    batch TEXT NOT NULL REFERENCES reservation_batches(ref),
    machine TEXT NOT NULL REFERENCES donated_machines(code),
    recommendation TEXT REFERENCES recommendation_notes(code),
    fit_state TEXT NOT NULL CHECK(fit_state IN ('fitted', 'unfit', 'skipped')),
    assigned_kit TEXT REFERENCES kit_sets(code),
    bench_ticket TEXT REFERENCES bench_receipts(ref),
    reservation_ref TEXT REFERENCES kit_reservations(ref),
    reason TEXT,
    detail TEXT,
    PRIMARY KEY(batch, machine)
);
CREATE INDEX batch_plan_state ON batch_plan_rows(batch, fit_state);
