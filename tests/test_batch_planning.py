"""Station-wide batch allocation: shared presser feet, ranks and atomic holds."""
from concurrent.futures import ThreadPoolExecutor

from runtime.errors import BusinessError
from tests import WorkshopTest, STATION

MEASURE = {
    "needle_system": "flat-130", "min_shank": 188, "max_shank": 209, "max_projection": 40,
    "foot_mount": "low-shank", "max_foot_width": 9,
}
NEEDLE_OF = {"KIT-COTTON": "N-FLAT-2", "KIT-DENIM": "N-FLAT-4"}
FOOT_OF = {"KIT-COTTON": "F-LOW-6", "KIT-DENIM": "F-LOW-9"}
EXTRA_MACHINES = ("MACHINE-18", "MACHINE-19", "MACHINE-20")


class BatchPlanningTests(WorkshopTest):
    def ask(self, machine, recommendation):
        return self.call("recommend-kit", {
            "recommendation": recommendation, "machine": machine,
            "query": "cotton narrow hems", "textile": "cotton",
        }, "viewer")

    def intake_measured(self, machine):
        self.intake(machine)
        self.gauge(machine, revision=0)

    def fleet(self, machines=EXTRA_MACHINES):
        self.shortlist()
        for ordinal, machine in enumerate(machines, 1):
            self.intake_measured(machine)
            self.ask(machine, f"LOOK-{ordinal}")
        refs = {"MACHINE-17": "LOOK-01"}
        refs.update({machine: f"LOOK-{ordinal}" for ordinal, machine in enumerate(machines, 1)})
        return refs

    def plan(self, batch, refs, machines):
        return self.call("plan-batch", {"batch": batch, "station": STATION, "machines": [
            {"machine": machine, "recommendation": refs[machine]} for machine in machines]})

    def witness_plan(self, plan, prefix):
        for row in plan["machines"]:
            if row["fit_state"] == "fitted":
                kit = row["assigned_kit"]
                self.call("witness-fit", {
                    "ref": f"{prefix}-{row['machine']}", "recommendation": row["recommendation"], "kit": kit,
                    "needle_stamp": NEEDLE_OF[kit], "foot_stamp": FOOT_OF[kit],
                }, "operator")

    def reserve_fitted(self, batch, plan, prefix):
        fitted = [row for row in plan["machines"] if row["fit_state"] == "fitted"]
        return self.call("reserve-batch", {"batch": batch, "reservations": [
            {"machine": row["machine"], "reservation": f"{prefix}-{row['machine']}"} for row in fitted]})

    def test_plan_keeps_more_machines_complete_than_greedy_top_rank(self):
        refs = self.fleet(("MACHINE-18", "MACHINE-19"))
        # Two shared F-LOW-6 feet cannot cover three cotton top choices, so one
        # machine must fall through to the denim kit instead of going unfit.
        plan = self.plan("BATCH-1", refs, ["MACHINE-17", "MACHINE-18", "MACHINE-19"])
        self.assertEqual(plan["fitted_count"], 3)
        kits = {row["machine"]: row["assigned_kit"] for row in plan["machines"]}
        self.assertEqual(sum(1 for kit in kits.values() if kit == "KIT-COTTON"), 2)
        self.assertIn("KIT-DENIM", kits.values())
        # Planning is advisory: no stock moved before signatures and reservation.
        self.assertEqual(self.call("stock-report", {"station": STATION}, "viewer")
                         ["eligible_totals"]["F-LOW-6"], 2)

    def test_unfit_machine_records_each_blocking_shortfall(self):
        refs = self.fleet(("MACHINE-18", "MACHINE-19", "MACHINE-20"))
        self.call("inspect-bin", {"bin": "BIN-F9", "inspection": "held", "evidence": "HOLD-F9"})
        plan = self.plan("BATCH-1", refs, ["MACHINE-17", "MACHINE-18", "MACHINE-19", "MACHINE-20"])
        self.assertEqual(plan["fitted_count"], 2)
        self.assertEqual(plan["unfit_count"], 2)
        unfit = next(row for row in plan["machines"] if row["fit_state"] == "unfit")
        self.assertEqual(unfit["reason"], "stock_shortage")
        self.assertEqual(unfit["detail"], [{"kit": "KIT-DENIM", "shortfall": {"F-LOW-9": 1}}])

    def test_batch_reservation_freezes_every_fitted_kit_together(self):
        refs = self.fleet(("MACHINE-18", "MACHINE-19"))
        plan = self.plan("BATCH-1", refs, ["MACHINE-17", "MACHINE-18", "MACHINE-19"])
        self.witness_plan(plan, "W")
        note = self.reserve_fitted("BATCH-1", plan, "RES")
        self.assertEqual(note["batch"]["state"], "reserved")
        for row in note["machines"]:
            if row["fit_state"] == "fitted":
                self.assertTrue(row["reservation"])
                self.assertTrue(row["picks"])
                self.assertIsNone(row["handoff"])
        self.assertEqual(self.call("stock-report", {"station": STATION, "sku": "F-LOW-6"}, "viewer")
                         ["eligible_totals"], {"F-LOW-6": 0})

    def test_failed_batch_reservation_rolls_back_all_stock_movement(self):
        refs = self.fleet(("MACHINE-18", "MACHINE-19"))
        plan = self.plan("BATCH-1", refs, ["MACHINE-17", "MACHINE-18", "MACHINE-19"])
        before = self.call("stock-report", {"station": STATION}, "viewer")["eligible_totals"]
        fitted = [row for row in plan["machines"] if row["fit_state"] == "fitted"]
        self.reject("reserve-batch", {"batch": "BATCH-1", "reservations": [
            {"machine": row["machine"], "reservation": f"R-{row['machine']}"} for row in fitted]})
        after = self.call("stock-report", {"station": STATION}, "viewer")["eligible_totals"]
        self.assertEqual(before, after)
        self.assertEqual(self.call("batch-note", {"batch": "BATCH-1"})["batch"]["state"], "drafted")

    def test_remeasurement_marks_old_recommendation_skipped_until_replanned(self):
        refs = self.fleet(("MACHINE-18",))
        self.gauge("MACHINE-18", revision=1, max_projection=37)
        plan = self.plan("BATCH-1", refs, ["MACHINE-17", "MACHINE-18"])
        stale = next(row for row in plan["machines"] if row["machine"] == "MACHINE-18")
        self.assertEqual(stale["fit_state"], "skipped")
        self.assertEqual(stale["reason"], "stale_measurement")
        # A current shortlist after the new reading re-enters the plan normally.
        current = self.ask("MACHINE-18", "LOOK-18-NEW")
        self.assertEqual(current["measurement"], 2)
        replanned = self.plan("BATCH-2", {**refs, "MACHINE-18": "LOOK-18-NEW"},
                              ["MACHINE-17", "MACHINE-18"])
        self.assertTrue(all(row["fit_state"] == "fitted" for row in replanned["machines"]))

    def test_quarantine_replans_allocation_and_keeps_original_signature_reason(self):
        refs = self.fleet(("MACHINE-18", "MACHINE-19"))
        first = self.plan("BATCH-1", refs, ["MACHINE-17", "MACHINE-18", "MACHINE-19"])
        self.witness_plan(first, "W1")
        signed = {row["machine"]: row["assigned_kit"]
                  for row in first["machines"] if row["fit_state"] == "fitted"}
        self.call("inspect-bin", {"bin": "BIN-FA", "inspection": "held", "evidence": "QUAR-FA"})
        second = self.plan("BATCH-2", refs, ["MACHINE-17", "MACHINE-18", "MACHINE-19"])
        states = {row["machine"]: (row["fit_state"], row["assigned_kit"], row["reason"], row["bench_ticket"])
                  for row in second["machines"]}
        # Every machine already has a bench signature, so each keeps its signed kit.
        # The two cotton signatures now hit the quarantined shared presser and the
        # denim signature is unaffected because it uses a different foot.
        for cotton_machine in ("MACHINE-17", "MACHINE-18"):
            fit_state, kit, reason, ticket = states[cotton_machine]
            self.assertEqual((fit_state, reason), ("unfit", "stock_shortage"))
            self.assertTrue(ticket)
        self.assertEqual(states["MACHINE-19"][:2], ("fitted", signed["MACHINE-19"]))
        detail = next(row for row in second["machines"] if row["machine"] == "MACHINE-17")["detail"]
        self.assertIn("F-LOW-6", {sku for blocked in detail for sku in blocked["shortfall"]})

    def test_unsigned_machine_replans_onto_another_kit_when_a_bin_is_held(self):
        refs = self.fleet(("MACHINE-18", "MACHINE-19"))
        self.call("inspect-bin", {"bin": "BIN-FA", "inspection": "held", "evidence": "QUAR-FA"})
        plan = self.plan("BATCH-1", refs, ["MACHINE-17", "MACHINE-18", "MACHINE-19"])
        # Only one F-LOW-6 remains and four N-FLAT-4 needles allow two denim kits,
        # so the maximum is two complete machines rather than three cotton tops.
        self.assertEqual(plan["fitted_count"], 2)
        fitted_kit = [row["assigned_kit"] for row in plan["machines"] if row["fit_state"] == "fitted"]
        self.assertEqual(fitted_kit, ["KIT-DENIM", "KIT-DENIM"])
        unfit = next(row for row in plan["machines"] if row["fit_state"] == "unfit")
        self.assertTrue(any(short["shortfall"].get("F-LOW-6") for short in unfit["detail"]))

    def test_concurrent_batches_never_split_the_same_bins(self):
        refs = self.fleet(("MACHINE-18", "MACHINE-19", "MACHINE-20"))
        first = self.plan("BA", refs, ["MACHINE-17", "MACHINE-18", "MACHINE-19"])
        second = self.plan("BB", refs, ["MACHINE-19", "MACHINE-20"])
        self.witness_plan(first, "WA")
        self.witness_plan(second, "WB")

        def reserve(item):
            plan, prefix = item
            fitted = [row for row in plan["machines"] if row["fit_state"] == "fitted"]
            try:
                self.call("reserve-batch", {"batch": plan["batch"]["ref"], "reservations": [
                    {"machine": row["machine"], "reservation": f"{prefix}-{row['machine']}"}
                    for row in fitted]})
                return "held"
            except BusinessError:
                return "blocked"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(reserve, [(first, "A"), (second, "B")]))
        self.assertEqual(sorted(outcomes), ["blocked", "held"])
        self.assertEqual(self.call("stock-report", {"station": STATION, "sku": "F-LOW-6"}, "viewer")
                         ["eligible_totals"], {"F-LOW-6": 0})

    def test_replayed_reservation_after_timeout_adds_no_new_hold(self):
        refs = self.fleet(("MACHINE-18", "MACHINE-19"))
        plan = self.plan("BATCH-1", refs, ["MACHINE-17", "MACHINE-18", "MACHINE-19"])
        self.witness_plan(plan, "W")
        fitted = [row for row in plan["machines"] if row["fit_state"] == "fitted"]
        body = {"batch": "BATCH-1", "reservations": [
            {"machine": row["machine"], "reservation": f"R-{row['machine']}"} for row in fitted]}
        first = self.call("reserve-batch", body)
        replay = self.call("reserve-batch", body)
        self.assertEqual(first["machines"], replay["machines"])
        held = self.call("bench-work", {"station": STATION, "status": "reserved"}, "operator")
        self.assertEqual(len(held["machines"]), len(fitted))

    def test_batch_note_exposes_actual_bins_and_incomplete_reasons(self):
        refs = self.fleet(("MACHINE-18", "MACHINE-19", "MACHINE-20"))
        plan = self.plan("BATCH-1", refs, ["MACHINE-17", "MACHINE-18", "MACHINE-19", "MACHINE-20"])
        self.witness_plan(plan, "W")
        note = self.reserve_fitted("BATCH-1", plan, "RES")
        for row in note["machines"]:
            if row["fit_state"] == "fitted":
                bins = {pick["bin"] for pick in row["picks"]}
                self.assertTrue(bins)
                self.assertTrue(all(pick["inspection"] == "approved" for pick in row["picks"]))
            else:
                self.assertTrue(row["reason"])

    def test_two_signatures_for_one_scarce_foot_never_over_commit_stock(self):
        refs = self.fleet(("MACHINE-18",))
        # Leave a single shared presser available for two cotton signatures.
        self.call("receive-lot", {"bin": "BIN-FB", "station": STATION, "sku": "F-LOW-6",
                                  "usable": 1, "inspection": "approved", "evidence": "TAG-BIN-FB"})
        self.call("inspect-bin", {"bin": "BIN-FA", "inspection": "held", "evidence": "QUAR-FA"})
        plan = self.plan("BATCH-1", refs, ["MACHINE-17", "MACHINE-18"])
        for row in plan["machines"]:
            self.call("witness-fit", {
                "ref": f"W-{row['machine']}", "recommendation": row["recommendation"],
                "kit": "KIT-COTTON", "needle_stamp": "N-FLAT-2", "foot_stamp": "F-LOW-6",
            }, "operator")
        replanned = self.plan("BATCH-2", refs, ["MACHINE-17", "MACHINE-18"])
        self.assertEqual(replanned["fitted_count"], 1)
        unfit = next(row for row in replanned["machines"] if row["fit_state"] == "unfit")
        self.assertEqual(unfit["detail"], [{"kit": "KIT-COTTON", "shortfall": {"F-LOW-6": 1}}])

    def test_batch_rejects_machine_from_another_station_and_duplicates(self):
        self.fleet(("MACHINE-18",))
        self.reject("plan-batch", {"batch": "BAD-1", "station": STATION, "machines": [
            {"machine": "MACHINE-17", "recommendation": "LOOK-01"},
            {"machine": "MACHINE-17", "recommendation": "LOOK-01"}]}, status=422)
        # HILL-BENCH has no measured machine in this fixture; build one there.
        self.call("accept-machine", {
            "machine": "MACHINE-30", "station": "HILL-BENCH", "maker_stamp": "Mesa-30",
            "stated_model": "Mending series 30", "drive": "hand", "donor_slip": "DONOR-30",
        }, "operator")
        self.call("verify-interface", {
            "machine": "MACHINE-30", "gauge_ticket": "G-30", "expected_revision": 0, **MEASURE}, "operator")
        self.ask("MACHINE-30", "LOOK-30")
        self.reject("plan-batch", {"batch": "BAD-2", "station": STATION, "machines": [
            {"machine": "MACHINE-17", "recommendation": "LOOK-01"},
            {"machine": "MACHINE-30", "recommendation": "LOOK-30"}]}, status=422)
