"""
FastAPI Application — entry point.
"""

import asyncio
import json
import uuid
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select

from api.config import settings
from api.database import init_db, close_db, async_session
from api.models.build import Build
from api.routes import router
from api.services.firebase import (
    init_firebase, get_new_leads, get_all_leads, update_lead_status, is_initialized,
    get_pending_parse_requests, update_parse_request,
    get_pending_signatures, mark_signature_processed,
    get_pending_retry_commands, clear_retry_command,
    deploy_database_rules,
)
from api.services.queue import BuildQueue

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)

logger = logging.getLogger(__name__)

# Global build queue — one build at a time
build_queue = BuildQueue(max_concurrent=1)


async def _process_build(build_id: str) -> None:
    """Process a single build from the queue through the full pipeline."""
    from api.pipeline.orchestrator import BuildOrchestrator
    from sqlalchemy.orm import selectinload

    async with async_session() as session:
        stmt = (
            select(Build)
            .where(Build.id == build_id)
            .options(
                selectinload(Build.phases),
                selectinload(Build.logs),
                selectinload(Build.pages),
            )
        )
        result = await session.execute(stmt)
        build = result.scalar_one_or_none()

        if not build:
            logger.error("Build %s not found in DB — skipping", build_id)
            return

        orchestrator = BuildOrchestrator(build, session)
        try:
            await orchestrator.run()
        except Exception as e:
            logger.error("Queued build %s failed: %s", build_id, e)


# ── Build Watchdog ──────────────────────────────────────────────
# Detects builds stuck in "running" with no progress and marks them
# "stalled" so the admin can see and retry.  Runs on startup (stale_minutes=0
# catches anything orphaned by the previous process) and periodically
# (stale_minutes=15 catches live hangs).

STALE_BUILD_MINUTES = 15  # a phase should never take this long


async def recover_stale_builds(stale_minutes: int = STALE_BUILD_MINUTES) -> int:
    """
    Find builds stuck in 'running' longer than *stale_minutes*.
    On startup call with stale_minutes=0 to catch every orphan.
    Returns count of builds marked stalled.
    """
    from sqlalchemy.orm import selectinload
    from api.services.firebase import sync_build_to_firebase
    from api.routes.activity import log_activity

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)
    stalled = 0

    async with async_session() as session:
        stmt = (
            select(Build)
            .where(Build.status == "running")
            .options(selectinload(Build.phases))
        )
        if stale_minutes > 0:
            # Only catch builds whose last activity is older than cutoff
            stmt = stmt.where(Build.started_at < cutoff)
        result = await session.execute(stmt)
        orphans = result.scalars().all()

        for build in orphans:
            # Determine which phase it was stuck on
            running_phase = next(
                (p for p in sorted(build.phases, key=lambda p: p.phase_number)
                 if p.status == "running"),
                None,
            )
            stuck_phase = running_phase.phase_name if running_phase else "unknown"
            stuck_num   = running_phase.phase_number if running_phase else "?"

            age_min = 0
            if build.started_at:
                age_min = int((datetime.now(timezone.utc) - build.started_at).total_seconds() / 60)

            reason = (
                f"Build stalled during phase {stuck_num} ({stuck_phase}) "
                f"after {age_min} min with no progress. "
                f"Use the Retry button to restart."
            )

            build.status = "stalled"
            build.error_message = reason
            await session.commit()

            # Sync to Firebase
            try:
                sync_build_to_firebase({
                    "short_id": build.short_id,
                    "client_name": build.client_name,
                    "niche": build.niche,
                    "email": build.email or "",
                    "status": "stalled",
                    "created_at": build.created_at.isoformat() if build.created_at else "",
                    "started_at": build.started_at.isoformat() if build.started_at else "",
                    "finished_at": "",
                    "live_url": build.live_url or "",
                    "repo_full": build.repo_full or "",
                    "pages_count": build.pages_count or 0,
                })
            except Exception:
                pass

            # Log to activity history
            try:
                await log_activity(
                    entity_type="build",
                    entity_id=build.short_id,
                    action="auto_stalled",
                    icon="⚠️🔧",
                    description=(
                        f"Build for {build.client_name} auto-marked stalled — "
                        f"stuck in phase {stuck_num} ({stuck_phase}) for {age_min} min"
                    ),
                    actor="system:watchdog",
                    metadata={
                        "stuck_phase": stuck_phase,
                        "stuck_phase_number": stuck_num,
                        "age_minutes": age_min,
                    },
                )
            except Exception:
                pass  # activity log is best-effort

            stalled += 1
            logger.warning(
                "⚠️  Watchdog: build %s (%s) stalled in phase %s/%s after %d min",
                build.short_id, build.client_name, stuck_num, stuck_phase, age_min,
            )

    return stalled


async def reconcile_firebase_leads() -> list[dict]:
    """
    Compare Firebase leads with PostgreSQL builds.
    Create build rows for any unprocessed leads and return them.
    """
    if not is_initialized():
        return []

    leads = get_all_leads()
    if not leads:
        return []

    missed: list[dict] = []

    # Emails / patterns that should never create builds (Playwright tests, etc.)
    _TEST_EMAILS = {"test@example.com", "e2e@test.com", "playwright@test.com"}

    async with async_session() as session:
        for lead in leads:
            fid = lead.get("firebase_id", "")
            if not fid:
                continue

            # Skip known test leads
            email = (lead.get("email") or "").strip().lower()
            if email in _TEST_EMAILS or email.endswith("@example.com"):
                update_lead_status(fid, "test-ignored")
                logger.debug("⏭️  Skipping test lead %s (%s)", fid, email)
                continue

            # Check if build already exists for this Firebase lead
            existing = await session.execute(
                select(Build).where(Build.firebase_id == fid)
            )
            if existing.scalar_one_or_none():
                continue  # Already tracked

            status = lead.get("status", "")
            if status not in ("new", "contacted"):
                continue  # Not a lead we should auto-process

            # Create build row
            short_id = uuid.uuid4().hex[:8]
            build = Build(
                short_id=short_id,
                firebase_id=fid,
                client_name=lead.get("business_name", lead.get("businessName", "Unknown")),
                niche=lead.get("niche", ""),
                goals=lead.get("goals", ""),
                email=lead.get("email", ""),
                source="firebase-poll",
                status="queued",
            )
            session.add(build)
            await session.commit()
            await session.refresh(build)

            update_lead_status(fid, "queued")
            missed.append({"build_id": str(build.id), "firebase_id": fid})
            logger.info(
                "🔄 Queued missed lead: %s (%s)",
                lead.get("business_name", "unknown"),
                fid,
            )

    return missed


async def reconcile_contracts_invoices_to_firebase() -> None:
    """
    On startup, re-sync all active contracts, invoices, and portfolio sites
    from Postgres → Firebase.
    This covers the case where the server was down and Firebase mirror is stale.
    Also picks up any pending signatures that arrived while we were offline.
    """
    if not is_initialized():
        return

    from api.models.contract import Contract, Invoice
    from api.services.firebase import sync_contract_to_firebase, sync_invoice_to_firebase, sync_portfolio_site_to_firebase, sync_activity_to_firebase, sync_build_to_firebase

    synced_contracts = 0
    synced_invoices = 0
    synced_portfolio = 0

    async with async_session() as session:
        # Re-sync all portfolio sites (complete builds)
        result = await session.execute(
            select(Build).where(Build.status.in_(["complete", "success"]))
        )
        builds = result.scalars().all()
        for b in builds:
            try:
                sync_portfolio_site_to_firebase({
                    "short_id": b.short_id,
                    "client_name": b.client_name or "",
                    "email": getattr(b, "email", "") or "",
                    "phone": getattr(b, "phone", "") or "",
                    "niche": b.niche or "",
                    "goals": b.goals or "",
                    "location": getattr(b, "location", "") or "",
                    "live_url": b.live_url or "",
                    "repo_name": b.repo_name or "",
                    "brand_colors": getattr(b, "brand_colors", "") or "",
                    "tagline": getattr(b, "tagline", "") or "",
                    "status": b.status or "complete",
                })
                # Also sync to builds/ node for admin dashboard Firebase fallback
                sync_build_to_firebase({
                    "short_id": b.short_id,
                    "client_name": b.client_name or "",
                    "niche": b.niche or "",
                    "email": getattr(b, "email", "") or "",
                    "status": b.status or "complete",
                    "created_at": b.created_at.isoformat() if b.created_at else "",
                    "started_at": b.started_at.isoformat() if getattr(b, "started_at", None) else "",
                    "finished_at": b.finished_at.isoformat() if getattr(b, "finished_at", None) else "",
                    "live_url": b.live_url or "",
                    "repo_full": getattr(b, "repo_full", "") or "",
                    "protected": getattr(b, "protected", False),
                })
                synced_portfolio += 1
            except Exception as e:
                logger.warning("Failed to sync portfolio %s to Firebase: %s", b.short_id, e)

        # Re-sync all non-cancelled contracts
        result = await session.execute(
            select(Contract).where(Contract.status.notin_(["cancelled"]))
        )
        contracts = result.scalars().all()
        for c in contracts:
            try:
                # Resolve build short_id if linked
                build_short_id = ""
                if c.build_id:
                    b = await session.execute(
                        select(Build.short_id).where(Build.id == c.build_id)
                    )
                    row = b.scalar_one_or_none()
                    if row:
                        build_short_id = row

                sync_contract_to_firebase({
                    "short_id": c.short_id,
                    "client_name": c.client_name,
                    "client_email": c.client_email,
                    "client_phone": c.client_phone or "",
                    "client_address": c.client_address or "",
                    "project_name": c.project_name,
                    "project_description": c.project_description or "",
                    "total_amount": float(c.total_amount or 0),
                    "deposit_amount": float(c.deposit_amount or 0),
                    "payment_method": c.payment_method or "",
                    "payment_terms": c.payment_terms or "",
                    "start_date": c.start_date.isoformat() if c.start_date else None,
                    "estimated_completion_date": c.estimated_completion_date.isoformat() if c.estimated_completion_date else None,
                    "clauses": c.clauses or [],
                    "custom_notes": c.custom_notes or "",
                    "status": c.status,
                    "signed_at": c.signed_at.isoformat() if c.signed_at else None,
                    "signer_name": c.signer_name,
                    "signature_data": c.signature_data,
                    "signer_ip": c.signer_ip or "",
                    "sign_token": c.sign_token or "",
                    "sent_at": c.sent_at.isoformat() if c.sent_at else None,
                    "build_short_id": build_short_id,
                })
                synced_contracts += 1
            except Exception as e:
                logger.warning("Failed to sync contract %s to Firebase: %s", c.short_id, e)

        # Re-sync all non-cancelled invoices
        result = await session.execute(
            select(Invoice).where(Invoice.status.notin_(["cancelled"]))
        )
        invoices = result.scalars().all()
        for inv in invoices:
            try:
                # Resolve contract short_id if linked
                contract_short_id = ""
                if inv.contract_id:
                    cr = await session.execute(
                        select(Contract.short_id).where(Contract.id == inv.contract_id)
                    )
                    row = cr.scalar_one_or_none()
                    if row:
                        contract_short_id = row

                plan = inv.payment_plan or []
                pending_installments = sum(1 for i in plan if i.get("status") in ("pending", "overdue"))
                sync_invoice_to_firebase({
                    "invoice_number": inv.invoice_number,
                    "client_name": inv.client_name,
                    "client_email": inv.client_email,
                    "total_amount": float(inv.total_amount or 0),
                    "subtotal": float(inv.subtotal or 0),
                    "tax_amount": float(inv.tax_amount or 0),
                    "amount_paid": float(inv.amount_paid or 0),
                    "payment_status": inv.payment_status or "unpaid",
                    "payment_method": inv.payment_method or "",
                    "status": inv.status,
                    "due_date": inv.due_date.isoformat() if inv.due_date else None,
                    "paid_at": inv.paid_at.isoformat() if inv.paid_at else None,
                    "contract_short_id": contract_short_id,
                    "items": inv.items or [],
                    "items_count": len(inv.items) if inv.items else 0,
                    "notes": inv.notes or "",
                    "payment_plan": plan,
                    "payment_plan_enabled": inv.payment_plan_enabled or "false",
                    "pending_installments": pending_installments,
                })
                synced_invoices += 1
            except Exception as e:
                logger.warning("Failed to sync invoice %s to Firebase: %s", inv.invoice_number, e)

        # Re-sync all activity logs
        from api.models.activity_log import ActivityLog
        synced_activity = 0
        result = await session.execute(
            select(ActivityLog).order_by(ActivityLog.created_at.desc()).limit(200)
        )
        logs = result.scalars().all()
        for log in logs:
            try:
                sync_activity_to_firebase({
                    "id": log.id,
                    "entity_type": log.entity_type,
                    "entity_id": log.entity_id,
                    "action": log.action,
                    "description": log.description,
                    "icon": log.icon,
                    "actor": log.actor,
                    "metadata": log.extra_data or {},
                    "created_at": log.created_at.isoformat() if log.created_at else None,
                })
                synced_activity += 1
            except Exception as e:
                logger.warning("Failed to sync activity %s to Firebase: %s", log.id, e)

    if synced_contracts or synced_invoices or synced_portfolio or synced_activity:
        logger.info(
            "🔄 Synced %d portfolio sites, %d contracts, %d invoices, %d activity logs → Firebase",
            synced_portfolio, synced_contracts, synced_invoices, synced_activity,
        )


async def check_payment_plan_reminders() -> None:
    """
    Check all invoices with active payment plans for installments that are
    due today or overdue, and send reminder emails if not already sent recently.
    Runs every ~5 min as part of the periodic poller.
    """
    from datetime import date, timedelta
    from api.models.contract import Invoice
    from api.services.email_service import send_email, build_payment_reminder_email
    from api.routes.activity import log_activity

    today = date.today()

    async with async_session() as session:
        # Get all invoices with payment plans that aren't fully paid
        result = await session.execute(
            select(Invoice).where(
                Invoice.payment_plan_enabled == "true",
                Invoice.payment_status.notin_(["paid"]),
                Invoice.status.notin_(["cancelled", "paid"]),
            )
        )
        invoices = result.scalars().all()

        if not invoices:
            return

        reminders_sent = 0

        for inv in invoices:
            plan = list(inv.payment_plan or [])
            if not plan:
                continue

            plan_changed = False
            for inst in plan:
                if inst.get("status") != "pending":
                    continue

                # Parse due_date
                try:
                    due = date.fromisoformat(inst["due_date"])
                except (ValueError, KeyError):
                    continue

                # Mark overdue if past due
                if due < today and inst.get("status") == "pending":
                    inst["status"] = "overdue"
                    plan_changed = True

                # Check if reminder is needed: due today, or overdue
                # Skip if reminder was sent in the last 3 days
                if due <= today:
                    last_reminder = inst.get("reminder_sent_at")
                    if last_reminder:
                        try:
                            from datetime import datetime as _dt
                            lr = _dt.fromisoformat(last_reminder.replace("Z", "+00:00"))
                            if (datetime.now(timezone.utc) - lr).days < 3:
                                continue  # Reminder sent recently
                        except Exception:
                            pass

                    # Send reminder
                    inst_amount = float(inst.get("amount", 0))
                    remaining = float(inv.total_amount or 0) - float(inv.amount_paid or 0)

                    try:
                        subject, html = build_payment_reminder_email(
                            client_name=inv.client_name,
                            invoice_number=inv.invoice_number,
                            installment_amount=f"{inst_amount:.2f}",
                            due_date=inst.get("due_date", ""),
                            remaining_balance=f"{remaining:.2f}",
                            payment_method=inv.payment_method or "",
                        )
                        email_result = await send_email(
                            to=inv.client_email,
                            subject=subject,
                            body_html=html,
                        )
                        if email_result["success"]:
                            inst["reminder_sent_at"] = datetime.now(timezone.utc).isoformat()
                            plan_changed = True
                            reminders_sent += 1

                            await log_activity(
                                entity_type="invoice", entity_id=inv.invoice_number,
                                action="auto_reminder_sent", icon="🤖🔔",
                                description=f"Auto-reminder sent to {inv.client_email} — ${inst_amount:.2f} due {inst.get('due_date', '')}",
                                metadata={
                                    "installment_id": inst.get("id"),
                                    "amount": inst_amount,
                                    "due_date": inst.get("due_date"),
                                    "auto": True,
                                },
                            )
                    except Exception as e:
                        logger.warning("Failed to send auto-reminder for %s: %s", inv.invoice_number, e)

                    break  # Only send one reminder per invoice per cycle

            if plan_changed:
                inv.payment_plan = plan
                await session.commit()

        if reminders_sent:
            logger.info("🔔 Sent %d automatic payment reminder(s)", reminders_sent)


async def process_firebase_retry_commands() -> None:
    """Pick up retry commands written to Firebase RTDB by the admin UI
    (when the admin can't reach the API directly)."""
    from api.services.firebase import get_pending_retry_commands, clear_retry_command, is_initialized
    from api.routes import _event_queues, _run_pipeline
    from sqlalchemy.orm import selectinload

    if not is_initialized():
        return

    commands = get_pending_retry_commands()
    if not commands:
        return

    for cmd in commands:
        short_id = cmd.get("build_id", "")
        key = cmd.get("_key", "")
        if not short_id:
            clear_retry_command(key, "error", "Missing build_id")
            continue

        logger.info("🔁 Firebase retry command for build %s", short_id)

        try:
            async with async_session() as session:
                stmt = (
                    select(Build)
                    .where(Build.short_id == short_id)
                    .options(
                        selectinload(Build.phases),
                        selectinload(Build.logs),
                        selectinload(Build.pages),
                    )
                )
                result = await session.execute(stmt)
                build = result.scalar_one_or_none()

                if not build:
                    clear_retry_command(key, "error", f"Build {short_id} not found")
                    continue

                if build.status not in ("stalled", "failed"):
                    clear_retry_command(key, "skipped", f"Build is '{build.status}', not stalled/failed")
                    continue

                # Clear partial phases, logs, and pages
                for phase in list(build.phases):
                    await session.delete(phase)
                for log in list(build.logs):
                    await session.delete(log)
                for page in list(build.pages):
                    await session.delete(page)

                build.status = "queued"
                build.started_at = None
                build.finished_at = None
                build.error_message = None
                build.blueprint = None
                build.design_system = None
                build.pages_count = None
                await session.commit()

                # Clear Firebase build sub-nodes
                try:
                    import firebase_admin.db as firebase_db_mod
                    ref = firebase_db_mod.reference(f"builds/{short_id}")
                    ref.update({
                        "status": "queued",
                        "started_at": "",
                        "finished_at": "",
                        "phases": None,
                        "log": None,
                    })
                except Exception:
                    pass

                # Launch pipeline
                _event_queues[short_id] = asyncio.Queue()
                asyncio.create_task(_run_pipeline(build.id, short_id))

                clear_retry_command(key, "done", f"Build {short_id} retrying")
                logger.info("✅ Firebase retry: build %s (%s) re-queued", short_id, build.client_name)

        except Exception as e:
            logger.error("Firebase retry command failed for %s: %s", short_id, e)
            clear_retry_command(key, "error", str(e))


async def _delete_build_internal(short_id: str) -> dict:
    """Shared delete logic — used by both the API route and the Firebase command poller.

    Returns dict with {deleted, client_name, repo_deleted, cleanup_errors}.
    Raises ValueError if the build can't be deleted.
    """
    from sqlalchemy.orm import selectinload
    import os, shutil

    async with async_session() as session:
        stmt = (
            select(Build)
            .where(Build.short_id == short_id)
            .options(
                selectinload(Build.phases),
                selectinload(Build.logs),
                selectinload(Build.pages),
            )
        )
        result = await session.execute(stmt)
        build = result.scalar_one_or_none()

        if not build:
            raise ValueError(f"Build {short_id} not found")
        if build.protected:
            raise ValueError(f"Build {short_id} is protected — unprotect first")
        if build.status == "running":
            raise ValueError(f"Build {short_id} is running — wait for it to finish")

        repo_name = build.repo_name
        repo_full = build.repo_full
        client_name = build.client_name

        # 1. Delete from DB (cascades)
        await session.delete(build)
        await session.commit()

    # 2. Cleanup GitHub repo + submodule (best-effort)
    cleanup_errors = []

    if repo_full:
        try:
            from api.services.git import try_cmd
            ok, output = await try_cmd(f'gh repo delete "{repo_full}" --yes', timeout=30)
            if ok:
                logger.info("🗑️ Deleted GitHub repo: %s", repo_full)
            else:
                cleanup_errors.append(f"GitHub repo delete failed: {output}")
                logger.warning("Failed to delete GitHub repo %s: %s", repo_full, output)
        except Exception as exc:
            cleanup_errors.append(f"GitHub repo delete error: {exc}")

    if repo_name:
        try:
            from api.services.git import try_cmd
            parent_repo = os.environ.get("MAIN_SITE_DIR", "/site/ajayadesign.github.io")
            if os.path.isdir(parent_repo):
                await try_cmd(f'git submodule deinit -f "{repo_name}"', cwd=parent_repo, timeout=30)
                await try_cmd(f'git rm -f "{repo_name}"', cwd=parent_repo, timeout=30)
                modules_path = os.path.join(parent_repo, ".git", "modules", repo_name)
                if os.path.isdir(modules_path):
                    shutil.rmtree(modules_path, ignore_errors=True)
                await try_cmd(
                    f'git add -A && git commit -m "chore: remove {repo_name} submodule (build deleted)"',
                    cwd=parent_repo, timeout=30,
                )
                await try_cmd('git push', cwd=parent_repo, timeout=60)
                logger.info("🗑️ Removed submodule: %s", repo_name)
            else:
                cleanup_errors.append(f"Parent repo not found at {parent_repo}")
        except Exception as exc:
            cleanup_errors.append(f"Submodule removal error: {exc}")

    # 3. Remove from Firebase
    try:
        import firebase_admin.db as firebase_db_mod
        firebase_db_mod.reference(f"builds/{short_id}").delete()
        logger.info("🗑️ Removed Firebase build data: %s", short_id)
    except Exception:
        pass

    logger.info("🗑️ Deleted build %s (%s) — repo: %s", short_id, client_name, repo_full or "none")

    return {
        "short_id": short_id,
        "deleted": True,
        "client_name": client_name,
        "repo_deleted": repo_full if repo_full and not cleanup_errors else None,
        "cleanup_errors": cleanup_errors if cleanup_errors else None,
    }


async def process_firebase_build_commands() -> None:
    """Pick up protect/delete commands written to Firebase RTDB by the admin UI
    (when the admin can't reach the API directly)."""
    from api.services.firebase import get_pending_build_commands, clear_build_command, is_initialized

    if not is_initialized():
        return

    # ── Protect commands ──
    for cmd in get_pending_build_commands("protect"):
        short_id = cmd.get("build_id", "")
        key = cmd.get("_key", "")
        if not short_id:
            clear_build_command("protect", key, "error", "Missing build_id")
            continue

        logger.info("🔒 Firebase protect command for build %s", short_id)
        try:
            async with async_session() as session:
                stmt = select(Build).where(Build.short_id == short_id)
                result = await session.execute(stmt)
                build = result.scalar_one_or_none()
                if not build:
                    clear_build_command("protect", key, "error", f"Build {short_id} not found")
                    continue

                build.protected = not build.protected
                await session.commit()
                new_state = build.protected

            # Sync to Firebase
            try:
                import firebase_admin.db as firebase_db_mod
                firebase_db_mod.reference(f"builds/{short_id}/protected").set(new_state)
            except Exception:
                pass

            label = "🔒 Protected" if new_state else "🔓 Unprotected"
            clear_build_command("protect", key, "done", f"{label} build {short_id}")
            logger.info("%s build %s (via Firebase command)", label, short_id)

        except Exception as e:
            logger.error("Firebase protect command failed for %s: %s", short_id, e)
            clear_build_command("protect", key, "error", str(e))

    # ── Delete commands ──
    for cmd in get_pending_build_commands("delete"):
        short_id = cmd.get("build_id", "")
        key = cmd.get("_key", "")
        if not short_id:
            clear_build_command("delete", key, "error", "Missing build_id")
            continue

        logger.info("🗑️ Firebase delete command for build %s", short_id)
        try:
            result = await _delete_build_internal(short_id)
            clear_build_command("delete", key, "done",
                               f"Deleted {result['client_name']} ({short_id})")
            logger.info("✅ Firebase delete: build %s deleted", short_id)

        except ValueError as ve:
            clear_build_command("delete", key, "error", str(ve))
            logger.warning("Firebase delete command rejected for %s: %s", short_id, ve)
        except Exception as e:
            logger.error("Firebase delete command failed for %s: %s", short_id, e)
            clear_build_command("delete", key, "error", str(e))


async def periodic_firebase_poll(interval: int = 60) -> None:
    """Poll Firebase for new leads, parse requests, signatures, and retry commands
    every ``interval`` seconds.
    Every 5th cycle (~5 min) also re-syncs contracts/invoices Postgres → Firebase
    and checks for overdue payment plan installments that need reminders."""
    cycle = 0
    RESYNC_EVERY = 5  # cycles — re-sync contracts/invoices every ~5 min

    while True:
        try:
            await asyncio.sleep(interval)
            if not is_initialized():
                continue

            cycle += 1

            # Poll for new leads
            leads = get_new_leads()
            if leads:
                logger.info("📡 Firebase poll found %d new leads", len(leads))
                missed = await reconcile_firebase_leads()
                for m in missed:
                    await build_queue.enqueue(m["build_id"])

            # Poll for parse requests
            await process_parse_requests()

            # Poll for signatures submitted via Firebase bridge
            await process_firebase_signatures()

            # Poll for quote approvals/declines via Firebase bridge
            await process_firebase_quote_approvals()

            # Poll for contract sends via Firebase fallback (email not yet sent)
            await process_firebase_contract_sends()

            # Poll for retry commands from the admin UI
            await process_firebase_retry_commands()

            # Poll for protect/delete commands from the admin UI
            await process_firebase_build_commands()

            # Periodically re-sync contracts & invoices → Firebase mirror,
            # check for payment reminders, and detect stalled builds
            if cycle % RESYNC_EVERY == 0:
                await reconcile_contracts_invoices_to_firebase()
                await check_payment_plan_reminders()

                # Watchdog: catch builds stuck in "running" for 15+ min
                stalled = await recover_stale_builds(STALE_BUILD_MINUTES)
                if stalled:
                    logger.warning("🔧 Watchdog recovered %d stalled build(s)", stalled)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("Firebase poll error: %s", e)


async def process_parse_requests() -> None:
    """Pick up pending parse_requests from Firebase, run AI extraction, write results back."""
    pending = get_pending_parse_requests()
    if not pending:
        return

    from api.services.ai import call_ai, extract_json
    from api.pipeline.prompts import PARSE_CLIENT_SYSTEM, parse_client_text

    for req in pending:
        rid = req["request_id"]
        raw_text = req.get("rawText", "")
        if len(raw_text) < 10:
            update_parse_request(rid, {
                "status": "failed",
                "error": "Text too short (min 10 chars)",
            })
            continue

        # Mark as processing so the admin sees the spinner update
        update_parse_request(rid, {"status": "processing"})
        logger.info("⚙️ Processing parse request %s (%d chars)", rid, len(raw_text))

        try:
            messages = [
                {"role": "system", "content": PARSE_CLIENT_SYSTEM},
                {"role": "user", "content": parse_client_text(raw_text)},
            ]
            raw_response = await call_ai(messages)
            parsed_data = extract_json(raw_response)
            confidence = parsed_data.pop("confidence", "medium")
            if confidence not in ("high", "medium", "low"):
                confidence = "medium"

            update_parse_request(rid, {
                "status": "complete",
                "result": {
                    "parsed": parsed_data,
                    "confidence": confidence,
                },
            })
            logger.info("✅ Parse request %s complete (confidence=%s)", rid, confidence)

        except Exception as exc:
            logger.error("❌ Parse request %s failed: %s", rid, exc)
            update_parse_request(rid, {
                "status": "failed",
                "error": str(exc),
            })


async def process_firebase_signatures() -> None:
    """
    Poll Firebase for contracts that clients signed via the public page.
    Same bridge pattern as leads: Firebase → API → Postgres.
    """
    pending = get_pending_signatures()
    if not pending:
        return

    from api.models.contract import Contract
    from api.services.email_service import (
        send_email, build_signed_notification_email,
    )
    from api.services.firebase import sync_contract_to_firebase
    from api.services.notify import send_telegram_contract_signed

    logger.info("🖊️ Found %d pending signature(s) in Firebase", len(pending))

    async with async_session() as session:
        for sig in pending:
            token = sig.get("sign_token", "")
            signer_name = sig.get("signer_name", "Unknown")
            signature_data = sig.get("signature_data", "")
            signed_at_ts = sig.get("signed_at")  # might be ISO string or timestamp

            if not token or not signature_data:
                logger.warning("Skipping malformed signature record: %s", token)
                mark_signature_processed(token)
                continue

            # Find contract in Postgres by sign_token
            result = await session.execute(
                select(Contract).where(Contract.sign_token == token)
            )
            contract = result.scalar_one_or_none()

            # If contract doesn't exist in Postgres (created via Firebase fallback),
            # create it from the signing data so it syncs to the local DB.
            if not contract:
                short_id = sig.get("short_id", token[:8])
                # Check if short_id already exists (avoid duplicates)
                existing = await session.execute(
                    select(Contract).where(Contract.short_id == short_id)
                )
                contract = existing.scalar_one_or_none()
                if contract:
                    # Contract exists with different sign_token — update it
                    contract.sign_token = token
                else:
                    logger.info("Creating contract %s from Firebase signing data", short_id)
                    from datetime import datetime as dt_cls, timezone as tz_cls
                    import uuid as uuid_mod
                    contract = Contract(
                        id=str(uuid_mod.uuid4()),
                        short_id=short_id,
                        client_name=sig.get("client_name", "Unknown"),
                        client_email=sig.get("client_email", ""),
                        project_name=sig.get("project_name", "Project"),
                        project_description=sig.get("project_description", ""),
                        total_amount=float(sig.get("total_amount", 0)),
                        deposit_amount=float(sig.get("deposit_amount", 0)),
                        payment_method=sig.get("payment_method", ""),
                        payment_terms=sig.get("payment_terms", ""),
                        clauses=sig.get("clauses", []),
                        custom_notes=sig.get("custom_notes", ""),
                        provider_name=sig.get("provider_name", "AjayaDesign"),
                        provider_email=sig.get("provider_email", "ajayadesign@gmail.com"),
                        sign_token=token,
                        status="sent",
                        sent_at=dt_cls.fromisoformat(sig["sent_at"]) if sig.get("sent_at") else dt_cls.now(tz_cls.utc),
                    )
                    session.add(contract)

            if contract.signed_at:
                logger.info("Contract %s already signed — marking processed", contract.short_id)
                mark_signature_processed(token)
                continue

            # Record the signature
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc)
            contract.signed_at = now
            contract.signature_data = signature_data
            contract.signer_name = signer_name
            contract.signer_ip = sig.get("signer_ip", "firebase-bridge")
            contract.status = "signed"

            await session.commit()
            await session.refresh(contract)

            logger.info("✅ Contract %s signed by %s (via Firebase bridge)",
                        contract.short_id, signer_name)

            # Log the signing activity
            from api.routes.activity import log_activity
            await log_activity(
                entity_type="contract", entity_id=contract.short_id,
                action="signed", icon="✍️",
                description=f"Contract signed by {signer_name} (via Firebase bridge)",
                actor=f"client:{signer_name}",
                metadata={"signer_name": signer_name, "signer_ip": sig.get("signer_ip", "firebase-bridge")},
            )

            # Sync back to Firebase contracts node
            try:
                sync_contract_to_firebase({
                    "short_id": contract.short_id,
                    "client_name": contract.client_name,
                    "client_email": contract.client_email,
                    "client_phone": contract.client_phone or "",
                    "client_address": contract.client_address or "",
                    "project_name": contract.project_name,
                    "project_description": contract.project_description or "",
                    "total_amount": float(contract.total_amount or 0),
                    "deposit_amount": float(contract.deposit_amount or 0),
                    "payment_method": contract.payment_method or "",
                    "payment_terms": contract.payment_terms or "",
                    "start_date": contract.start_date.isoformat() if contract.start_date else None,
                    "estimated_completion_date": contract.estimated_completion_date.isoformat() if contract.estimated_completion_date else None,
                    "clauses": contract.clauses or [],
                    "custom_notes": contract.custom_notes or "",
                    "status": "signed",
                    "signed_at": now.isoformat(),
                    "signer_name": signer_name,
                    "signature_data": contract.signature_data,
                    "signer_ip": contract.signer_ip or "",
                    "sign_token": contract.sign_token or "",
                    "sent_at": contract.sent_at.isoformat() if contract.sent_at else None,
                })
            except Exception:
                pass

            # Mark Firebase signing record as processed
            mark_signature_processed(token)

            # Send notification to admin (email + Telegram)
            try:
                subject, html = build_signed_notification_email(
                    contract.short_id,
                    contract.client_name,
                    contract.project_name,
                    now.strftime("%B %d, %Y at %I:%M %p UTC"),
                )
                await send_email(
                    to=contract.provider_email or "ajayadesign@gmail.com",
                    subject=subject,
                    body_html=html,
                )
            except Exception as e:
                logger.warning("Failed to send signing email notification: %s", e)

            try:
                from datetime import timezone, timedelta
                cst = timezone(timedelta(hours=-6))
                now_cst = now.replace(tzinfo=timezone.utc).astimezone(cst)
                await send_telegram_contract_signed(
                    contract_id=contract.short_id,
                    client_name=contract.client_name,
                    project_name=contract.project_name,
                    total_amount=float(contract.total_amount or 0),
                    signer_name=signer_name,
                    signed_at=now_cst.strftime("%B %d, %Y at %I:%M %p CST"),
                )
            except Exception as e:
                logger.warning("Failed to send signing Telegram notification: %s", e)


async def process_firebase_contract_sends() -> None:
    """
    Poll Firebase signing/ for contracts published from the frontend
    (Firebase fallback) that still need the email sent via SMTP.
    """
    from api.services.firebase import (
        get_pending_contract_sends, mark_contract_email_sent,
    )
    from api.services.email_service import build_contract_email, send_email

    pending = get_pending_contract_sends()
    if not pending:
        return

    logger.info("📧 Found %d pending contract email(s) in Firebase", len(pending))

    for entry in pending:
        token = entry.get("sign_token", "")
        client_name = entry.get("client_name", "Client")
        client_email = entry.get("client_email", "")
        project_name = entry.get("project_name", "Project")
        provider_name = entry.get("provider_name", "AjayaDesign")

        if not client_email:
            logger.warning("Skipping contract send — no client_email for token %s", token)
            mark_contract_email_sent(token)
            continue

        sign_url = f"https://ajayadesign.github.io/admin/sign.html?token={token}"

        subject, html = build_contract_email(
            client_name=client_name,
            project_name=project_name,
            sign_url=sign_url,
            provider_name=provider_name,
        )

        try:
            result = await send_email(
                to=client_email,
                subject=subject,
                body_html=html,
            )
            if result.get("success"):
                logger.info("✅ Contract email sent to %s (token %s)", client_email, token)
                mark_contract_email_sent(token)

                # Log activity
                try:
                    from api.routes.activity import log_activity
                    await log_activity(
                        entity_type="contract",
                        entity_id=entry.get("short_id", token[:8]),
                        action="sent",
                        icon="📧",
                        description=f"Contract emailed to {client_email} (Firebase bridge)",
                        metadata={"client_email": client_email, "sign_token": token},
                    )
                except Exception as e:
                    logger.warning("Failed to log contract send activity: %s", e)
            else:
                logger.error("Contract email to %s failed: %s", client_email, result)
        except Exception as e:
            logger.error("Contract email send error for %s: %s", client_email, e)


async def process_firebase_quote_approvals() -> None:
    """
    Poll Firebase for quotes that clients approved or declined via the public page.
    Same bridge pattern as contract signatures: Firebase → API → Postgres → email/Telegram.
    """
    from api.services.firebase import (
        get_pending_quote_approvals, mark_quote_approval_processed,
        sync_quote_to_firebase,
    )

    pending = get_pending_quote_approvals()
    if not pending:
        return

    from api.models.quote import Quote
    from api.services.email_service import (
        send_email,
        build_quote_approved_notification_email,
        build_quote_declined_notification_email,
    )
    from api.services.notify import (
        send_telegram_quote_approved,
        send_telegram_quote_declined,
    )

    logger.info("📋 Found %d pending quote approval(s) in Firebase", len(pending))

    async with async_session() as session:
        for entry in pending:
            view_token = entry.get("view_token", "")
            status = entry.get("status", "")
            signer_name = entry.get("signer_name", "")
            signature_data = entry.get("signature_data", "")
            approved_at_str = entry.get("approved_at")
            declined_at_str = entry.get("declined_at")

            if not view_token:
                continue

            # Find the quote in Postgres by view_token
            result = await session.execute(
                select(Quote).where(Quote.view_token == view_token)
            )
            quote = result.scalar_one_or_none()
            if not quote:
                logger.warning("Quote approval for unknown token %s — skipping", view_token)
                mark_quote_approval_processed(view_token)
                continue

            # Skip if already processed
            if status == "approved" and quote.approved_at:
                logger.info("Quote %s already approved — marking processed", quote.short_id)
                mark_quote_approval_processed(view_token)
                continue

            if status == "declined" and quote.status == "declined":
                logger.info("Quote %s already declined — marking processed", quote.short_id)
                mark_quote_approval_processed(view_token)
                continue

            from datetime import datetime, timezone as tz
            now = datetime.now(tz.utc)

            if status == "approved":
                # Record the approval in Postgres
                quote.status = "approved"
                quote.approved_at = now
                quote.signer_name = signer_name
                quote.signature_data = signature_data
                await session.commit()
                await session.refresh(quote)

                logger.info("✅ Quote %s approved by %s (via Firebase bridge)",
                            quote.short_id, signer_name)

                # Log activity
                from api.routes.activity import log_activity
                await log_activity(
                    entity_type="quote", entity_id=quote.short_id,
                    action="approved", icon="✅",
                    description=f"Quote approved by {signer_name} (via Firebase bridge)",
                    actor=f"client:{signer_name}",
                    metadata={"signer_name": signer_name},
                )

                # Sync back to Firebase quotes/ node so admin dashboard sees it
                try:
                    sync_quote_to_firebase({
                        "short_id": quote.short_id,
                        "client_name": quote.client_name,
                        "client_email": quote.client_email,
                        "project_name": quote.project_name,
                        "project_description": quote.project_description or "",
                        "deliverables": quote.deliverables or [],
                        "subtotal": float(quote.subtotal or 0),
                        "tax_rate": float(quote.tax_rate or 0),
                        "tax_amount": float(quote.tax_amount or 0),
                        "total_amount": float(quote.total_amount or 0),
                        "payment_schedule": quote.payment_schedule or "",
                        "valid_days": quote.valid_days or 30,
                        "custom_notes": quote.custom_notes or "",
                        "revision": quote.revision or 1,
                        "status": "approved",
                        "approved_at": now.isoformat(),
                        "signer_name": signer_name,
                        "signature_data": signature_data,
                        "view_token": str(quote.view_token),
                    })
                except Exception:
                    pass

                # Mark Firebase quote_viewer entry as processed
                mark_quote_approval_processed(view_token)

                # Send admin email notification
                try:
                    from datetime import timedelta
                    cst = tz(timedelta(hours=-6))
                    now_cst = now.astimezone(cst)
                    subject, html = build_quote_approved_notification_email(
                        quote.short_id,
                        quote.client_name,
                        quote.project_name,
                        float(quote.total_amount or 0),
                        signer_name,
                        now_cst.strftime("%B %d, %Y at %I:%M %p CST"),
                    )
                    await send_email(
                        to=quote.provider_email or "ajayadesign@gmail.com",
                        subject=subject,
                        body_html=html,
                    )
                except Exception as e:
                    logger.warning("Failed to send quote approval email: %s", e)

                # Send Telegram notification
                try:
                    from datetime import timedelta
                    cst = tz(timedelta(hours=-6))
                    now_cst = now.astimezone(cst)
                    await send_telegram_quote_approved(
                        quote_id=quote.short_id,
                        client_name=quote.client_name,
                        project_name=quote.project_name,
                        total_amount=float(quote.total_amount or 0),
                        signer_name=signer_name,
                        approved_at=now_cst.strftime("%B %d, %Y at %I:%M %p CST"),
                    )
                except Exception as e:
                    logger.warning("Failed to send quote approval Telegram: %s", e)

            elif status == "declined":
                # Record decline in Postgres
                quote.status = "declined"
                await session.commit()
                await session.refresh(quote)

                logger.info("❌ Quote %s declined (via Firebase bridge)", quote.short_id)

                # Log activity
                from api.routes.activity import log_activity
                await log_activity(
                    entity_type="quote", entity_id=quote.short_id,
                    action="declined", icon="❌",
                    description=f"Quote declined by client (via Firebase bridge)",
                    actor="client",
                )

                # Sync back to Firebase quotes/ node
                try:
                    sync_quote_to_firebase({
                        "short_id": quote.short_id,
                        "client_name": quote.client_name,
                        "client_email": quote.client_email,
                        "project_name": quote.project_name,
                        "project_description": quote.project_description or "",
                        "deliverables": quote.deliverables or [],
                        "total_amount": float(quote.total_amount or 0),
                        "status": "declined",
                        "view_token": str(quote.view_token),
                    })
                except Exception:
                    pass

                mark_quote_approval_processed(view_token)

                # Send admin email notification
                try:
                    from datetime import timedelta
                    cst = tz(timedelta(hours=-6))
                    now_cst = now.astimezone(cst)
                    subject, html = build_quote_declined_notification_email(
                        quote.short_id,
                        quote.client_name,
                        quote.project_name,
                        now_cst.strftime("%B %d, %Y at %I:%M %p CST"),
                    )
                    await send_email(
                        to=quote.provider_email or "ajayadesign@gmail.com",
                        subject=subject,
                        body_html=html,
                    )
                except Exception as e:
                    logger.warning("Failed to send quote decline email: %s", e)

                # Send Telegram notification
                try:
                    from datetime import timedelta
                    cst = tz(timedelta(hours=-6))
                    now_cst = now.astimezone(cst)
                    await send_telegram_quote_declined(
                        quote_id=quote.short_id,
                        client_name=quote.client_name,
                        project_name=quote.project_name,
                        declined_at=now_cst.strftime("%B %d, %Y at %I:%M %p CST"),
                    )
                except Exception as e:
                    logger.warning("Failed to send quote decline Telegram: %s", e)


async def _migrate_protected_column():
    """One-time migration: add 'protected' column and protect the 4 paying-customer builds."""
    from sqlalchemy import text
    async with async_session() as session:
        # Add column if missing (PostgreSQL supports IF NOT EXISTS)
        await session.execute(text(
            "ALTER TABLE builds ADD COLUMN IF NOT EXISTS protected BOOLEAN DEFAULT false"
        ))
        # Protect only the 4 paying-customer builds (by short_id)
        result = await session.execute(text(
            "UPDATE builds SET protected = true "
            "WHERE short_id IN (:s1, :s2, :s3, :s4) AND protected = false"
        ), {"s1": "95a213fe", "s2": "de0460c4", "s3": "9aae04a4", "s4": "efccf3b6"})
        # Make sure non-paying builds stay unprotected
        await session.execute(text(
            "UPDATE builds SET protected = false "
            "WHERE short_id NOT IN (:s1, :s2, :s3, :s4) AND protected = true"
        ), {"s1": "95a213fe", "s2": "de0460c4", "s3": "9aae04a4", "s4": "efccf3b6"})
        await session.commit()
        if result.rowcount:
            logger.info("🔒 Protected %d build(s)", result.rowcount)
        else:
            logger.info("🔒 Protection migration OK — no changes needed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup / shutdown hook."""
    logger.info("🚀 Starting AjayaDesign Automation API v2.0.0-python")
    # Ensure all models are registered with Base.metadata before create_all
    import api.models.smtp_provider  # noqa: F401
    await init_db()
    logger.info("✅ Database ready")

    # Run column migrations (adds new columns to existing tables)
    from api.migrations import run_migrations
    await run_migrations()
    logger.info("✅ Migrations complete")

    # Migrate: add 'protected' column if it doesn't exist, and protect existing builds
    await _migrate_protected_column()

    # Recover builds orphaned by a previous API restart (stale_minutes=0 → all running)
    stalled_count = await recover_stale_builds(stale_minutes=0)
    if stalled_count:
        logger.warning("⚠️  Startup: recovered %d orphaned build(s) → marked stalled", stalled_count)

    # Initialize Firebase bridge (optional — needs service account key)
    fb_ok = init_firebase(
        cred_path=settings.firebase_cred_path,
        db_url=settings.firebase_db_url,
    )
    if fb_ok:
        logger.info("✅ Firebase bridge ready")

        # Deploy RTDB security rules (idempotent)
        logger.info("⏳ Deploying RTDB rules...")
        deploy_database_rules()
        logger.info("✅ RTDB rules deployed")

        # Reconcile any missed leads
        logger.info("⏳ Reconciling Firebase leads...")
        missed = await reconcile_firebase_leads()
        logger.info("✅ Reconciled %d leads", len(missed) if missed else 0)
        if missed:
            logger.info("🔄 Found %d unprocessed leads — queueing builds", len(missed))

        # Pick up any signatures submitted while we were offline
        logger.info("⏳ Processing Firebase signatures...")
        await process_firebase_signatures()
        logger.info("✅ Signatures processed")

        # Pick up protect/delete commands submitted while we were offline
        logger.info("⏳ Processing Firebase build commands...")
        await process_firebase_build_commands()
        logger.info("✅ Build commands processed")

        # Re-sync active contracts & invoices → Firebase mirror
        logger.info("⏳ Reconciling contracts/invoices to Firebase...")
        await reconcile_contracts_invoices_to_firebase()
        logger.info("✅ Contracts/invoices reconciled")

        # Check if Firebase outreach data needs rebuilding
        try:
            from api.services.firebase_summarizer import check_and_rebuild_on_boot
            async with async_session() as outreach_session:
                await check_and_rebuild_on_boot(outreach_session)
        except Exception as e:
            logger.warning("Outreach Firebase boot check skipped: %s", e)

        # Initialize outreach geo-rings (idempotent)
        try:
            from api.services.crawl_engine import ensure_default_rings
            await ensure_default_rings()
            logger.info("✅ Outreach geo-rings initialized")
        except Exception as e:
            logger.warning("Outreach ring init skipped: %s", e)

        # Wire up the queue processor
        build_queue.set_processor(_process_build)

        for m in missed:
            await build_queue.enqueue(m["build_id"])
    else:
        logger.info("ℹ️ Firebase bridge disabled (no credentials)")

    # Start periodic poller
    poller_task = asyncio.create_task(
        periodic_firebase_poll(interval=settings.firebase_poll_interval)
    )

    # Start Firebase lead/audit watcher (Telegram notifications)
    lead_watcher_task = None
    try:
        from api.services.lead_watcher import poll_firebase_leads
        lead_watcher_task = asyncio.create_task(poll_firebase_leads())
        logger.info("🔔 Lead watcher started (Telegram notifications for new leads/audits)")
    except Exception as e:
        logger.warning("Lead watcher failed to start: %s", e)

    # Start Stripe checkout poller (auto-provision + Telegram notifications)
    stripe_poller_task = None
    try:
        from api.services.stripe_poller import poll_stripe_sessions
        stripe_poller_task = asyncio.create_task(poll_stripe_sessions())
    except Exception as e:
        logger.warning("Stripe poller failed to start: %s", e)

    # ── Start APScheduler for outreach engine jobs ──
    outreach_scheduler = None
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
        from apscheduler.triggers.interval import IntervalTrigger

        outreach_scheduler = AsyncIOScheduler(timezone="America/Chicago")

        # Send queue processor — every 15 minutes during business hours
        async def _process_send_queue():
            try:
                from api.services.cadence_engine import process_send_queue
                await process_send_queue()
            except Exception as e:
                logger.error("Outreach send queue error: %s", e)

        outreach_scheduler.add_job(
            _process_send_queue,
            IntervalTrigger(minutes=15),
            id="outreach_send_queue",
            replace_existing=True,
            misfire_grace_time=900,  # 15 min — run if missed during sleep
        )

        # Batch enqueue — once daily at 8 AM CT
        async def _batch_enqueue():
            try:
                from api.services.cadence_engine import batch_enqueue_prospects
                count = await batch_enqueue_prospects(limit=10)
                logger.info("Outreach: enqueued %d prospects", count)
            except Exception as e:
                logger.error("Outreach enqueue error: %s", e)

        outreach_scheduler.add_job(
            _batch_enqueue,
            CronTrigger(hour=8, minute=0),
            id="outreach_batch_enqueue",
            replace_existing=True,
            misfire_grace_time=14400,  # 4 hours — run if woke up late
        )

        # Firebase daily summary — every day at 8 PM CT
        async def _daily_summary():
            try:
                from api.services.firebase_summarizer import push_all_outreach_stats
                async with async_session() as db:
                    await push_all_outreach_stats(db)
            except Exception as e:
                logger.error("Outreach summary error: %s", e)

        outreach_scheduler.add_job(
            _daily_summary,
            CronTrigger(hour=20, minute=0),
            id="outreach_daily_summary",
            replace_existing=True,
            misfire_grace_time=14400,  # 4 hours — run if woke up late
        )

        # Firebase janitor — nightly at 3 AM CT
        async def _nightly_janitor():
            try:
                from api.services.firebase_janitor import nightly_prune
                await nightly_prune()
            except Exception as e:
                logger.error("Firebase janitor error: %s", e)

        outreach_scheduler.add_job(
            _nightly_janitor,
            CronTrigger(hour=3, minute=0),
            id="outreach_nightly_janitor",
            replace_existing=True,
            misfire_grace_time=14400,  # 4 hours — run if woke up late
        )

        # Health snapshot — every hour
        async def _health_snapshot():
            try:
                from api.services.firebase_summarizer import push_health_snapshot
                await push_health_snapshot()
            except Exception as e:
                logger.error("Outreach health snapshot error: %s", e)

        outreach_scheduler.add_job(
            _health_snapshot,
            IntervalTrigger(hours=1),
            id="outreach_health_snapshot",
            replace_existing=True,
            misfire_grace_time=3600,  # 1 hour — run if missed during sleep
        )

        # RTDB tracking sync — every 2 minutes, picks up open/click/unsub from Firebase
        async def _sync_tracking_events():
            try:
                from api.services.tracking_sync import sync_tracking_from_rtdb
                await sync_tracking_from_rtdb()
            except Exception as e:
                logger.error("Tracking sync error: %s", e)

        outreach_scheduler.add_job(
            _sync_tracking_events,
            IntervalTrigger(minutes=2),
            id="outreach_tracking_sync",
            replace_existing=True,
            misfire_grace_time=120,  # 2 min — run if missed during sleep
        )

        # Monthly site-analytics archiver — 1st of each month at 2 AM CT
        async def _archive_site_analytics():
            try:
                from api.services.analytics_archiver import archive_site_analytics
                await archive_site_analytics()
            except Exception as e:
                logger.error("Analytics archiver error: %s", e)

        outreach_scheduler.add_job(
            _archive_site_analytics,
            CronTrigger(day=1, hour=2, minute=0),
            id="monthly_analytics_archive",
            replace_existing=True,
            misfire_grace_time=259200,  # 3 days — run missed job on restart
        )

        # IMAP bounce checker — every 5 minutes
        async def _check_bounces():
            try:
                from api.services.bounce_checker import check_bounces
                result = await check_bounces()
                if result.get("bounced", 0) > 0:
                    logger.info("Bounce check: %d new bounces detected", result["bounced"])
            except Exception as e:
                logger.error("Bounce checker error: %s", e)

        outreach_scheduler.add_job(
            _check_bounces,
            IntervalTrigger(minutes=5),
            id="outreach_bounce_checker",
            replace_existing=True,
            misfire_grace_time=300,  # 5 min
        )

        # IMAP reply detector — every 5 minutes
        async def _check_replies():
            try:
                from api.services.bounce_checker import check_replies
                result = await check_replies()
                if result.get("replies_found", 0) > 0:
                    logger.info("Reply check: %d replies detected", result["replies_found"])
            except Exception as e:
                logger.error("Reply checker error: %s", e)

        outreach_scheduler.add_job(
            _check_replies,
            IntervalTrigger(minutes=5),
            id="outreach_reply_checker",
            replace_existing=True,
            misfire_grace_time=300,  # 5 min
        )

        outreach_scheduler.start()
        logger.info("✅ Outreach scheduler started (9 jobs)")

        # Run analytics catch-up in case the cron window was missed
        try:
            from api.services.analytics_archiver import catch_up_if_needed
            asyncio.create_task(catch_up_if_needed())
        except Exception as e:
            logger.warning("Analytics catch-up check failed: %s", e)

    except ImportError:
        logger.info("ℹ️ APScheduler not installed — outreach scheduler disabled")
    except Exception as e:
        logger.warning("Outreach scheduler failed to start: %s", e)

    # ── Start Agent Orchestration Scheduler (11 HTTP agents) ──
    agent_scheduler = None
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
        from apscheduler.triggers.interval import IntervalTrigger

        agent_scheduler = AsyncIOScheduler(timezone="America/Chicago")

        # Define agent heartbeat caller
        async def trigger_agent(agent_name: str, endpoint: str, context: dict):
            """Call an agent heartbeat endpoint."""
            try:
                from api.routes.agents import HeartbeatRequest

                request = HeartbeatRequest(
                    agent_id=f"auto-{agent_name}",
                    company_id="ajayadesign",
                    goal=f"Automated {agent_name} cycle",
                    budget_remaining=10000.0,  # $10k monthly budget
                    context=context
                )

                # Import the specific heartbeat handler
                if "scout" in endpoint:
                    from api.routes.agents import scout_heartbeat
                    result = await scout_heartbeat(request)
                elif "audit" in endpoint:
                    from api.routes.agents import audit_heartbeat
                    result = await audit_heartbeat(request)
                elif "copywriter" in endpoint:
                    from api.routes.agents import copywriter_heartbeat
                    result = await copywriter_heartbeat(request)
                elif "enrichment" in endpoint:
                    from api.routes.agents import enrichment_heartbeat
                    result = await enrichment_heartbeat(request)
                elif "scoring" in endpoint:
                    from api.routes.agents import scoring_heartbeat
                    result = await scoring_heartbeat(request)
                elif "email-qa" in endpoint:
                    from api.routes.agents import email_qa_heartbeat
                    result = await email_qa_heartbeat(request)
                elif "pipeline-monitor" in endpoint:
                    from api.routes.agents import pipeline_monitor_heartbeat
                    result = await pipeline_monitor_heartbeat(request)
                elif "sales-qualification" in endpoint:
                    from api.routes.agents import sales_qualification_heartbeat
                    result = await sales_qualification_heartbeat(request)
                elif "proposal-generator" in endpoint:
                    from api.routes.agents import proposal_generator_heartbeat
                    result = await proposal_generator_heartbeat(request)
                elif "contract" in endpoint:
                    from api.routes.agents import contract_heartbeat
                    result = await contract_heartbeat(request)
                elif "onboarding" in endpoint:
                    from api.routes.agents import onboarding_heartbeat
                    result = await onboarding_heartbeat(request)
                else:
                    logger.error(f"Unknown agent endpoint: {endpoint}")
                    return

                if result.status == "success":
                    logger.info(f"✅ {agent_name}: {result.message}")
                else:
                    logger.warning(f"⚠️  {agent_name}: {result.message}")

            except Exception as e:
                logger.error(f"❌ {agent_name} failed: {e}", exc_info=True)

        # ────────────────────────────────────────────────────────────
        # PHASE 1 AGENTS (Discovery & Outreach)
        # ────────────────────────────────────────────────────────────

        # Scout Agent #1 - Manor (every 6 hours)
        agent_scheduler.add_job(
            trigger_agent,
            CronTrigger(hour="*/6", minute=0),
            args=["Scout-Manor", "/api/v1/agents/scout/heartbeat", {"geo_ring": "Manor", "limit": 30}],
            id="agent_scout_manor",
            replace_existing=True,
            misfire_grace_time=3600,
        )

        # Website Audit Agent (every 20 minutes)
        agent_scheduler.add_job(
            trigger_agent,
            IntervalTrigger(minutes=20),
            args=["Audit", "/api/v1/agents/audit/heartbeat", {"batch_size": 15, "timeout_seconds": 60}],
            id="agent_audit",
            replace_existing=True,
            misfire_grace_time=1200,
        )

        # Email Copywriter Agent (every 3 hours)
        agent_scheduler.add_job(
            trigger_agent,
            CronTrigger(hour="*/3", minute=0),
            args=["Copywriter", "/api/v1/agents/copywriter/heartbeat", {
                "min_wp_score": 60,
                "batch_size": 30,
                "ai_provider": "github-models"
            }],
            id="agent_copywriter",
            replace_existing=True,
            misfire_grace_time=3600,
        )

        # ────────────────────────────────────────────────────────────
        # PHASE 2 AGENTS (Enrichment & Quality)
        # ────────────────────────────────────────────────────────────

        # Scout Agent #2 - Pflugerville (every 6 hours, offset 1 hour)
        agent_scheduler.add_job(
            trigger_agent,
            CronTrigger(hour="1,7,13,19", minute=0),
            args=["Scout-Pflugerville", "/api/v1/agents/scout/heartbeat", {"geo_ring": "Pflugerville", "limit": 30}],
            id="agent_scout_pflugerville",
            replace_existing=True,
            misfire_grace_time=3600,
        )

        # Data Enrichment Agent (every 30 minutes)
        agent_scheduler.add_job(
            trigger_agent,
            IntervalTrigger(minutes=30),
            args=["Enrichment", "/api/v1/agents/enrichment/heartbeat", {
                "batch_size": 20,
                "timeout_seconds": 120
            }],
            id="agent_enrichment",
            replace_existing=True,
            misfire_grace_time=1800,
        )

        # Scoring Agent (every 25 minutes)
        agent_scheduler.add_job(
            trigger_agent,
            IntervalTrigger(minutes=25),
            args=["Scoring", "/api/v1/agents/scoring/heartbeat", {"batch_size": 50}],
            id="agent_scoring",
            replace_existing=True,
            misfire_grace_time=1500,
        )

        # Email QA Agent (every 30 minutes)
        agent_scheduler.add_job(
            trigger_agent,
            IntervalTrigger(minutes=30),
            args=["EmailQA", "/api/v1/agents/email-qa/heartbeat", {
                "batch_size": 30,
                "auto_approve_threshold": 0.90,
                "ai_provider": "github-models"
            }],
            id="agent_email_qa",
            replace_existing=True,
            misfire_grace_time=1800,
        )

        # Pipeline Monitor (every 30 minutes)
        agent_scheduler.add_job(
            trigger_agent,
            IntervalTrigger(minutes=30),
            args=["PipelineMonitor", "/api/v1/agents/pipeline-monitor/heartbeat", {}],
            id="agent_pipeline_monitor",
            replace_existing=True,
            misfire_grace_time=1800,
        )

        # ────────────────────────────────────────────────────────────
        # PHASE 3 AGENTS (Autonomous Sales)
        # ────────────────────────────────────────────────────────────

        # Sales Qualification Agent (every hour)
        agent_scheduler.add_job(
            trigger_agent,
            IntervalTrigger(hours=1),
            args=["SalesQualification", "/api/v1/agents/sales-qualification/heartbeat", {
                "batch_size": 20,
                "ai_provider": "github-models",
                "calendly_link": "https://calendly.com/ajayadesign/30min"
            }],
            id="agent_sales_qualification",
            replace_existing=True,
            misfire_grace_time=3600,
        )

        # Proposal Generator (every 2 hours)
        agent_scheduler.add_job(
            trigger_agent,
            CronTrigger(hour="*/2", minute=0),
            args=["ProposalGenerator", "/api/v1/agents/proposal-generator/heartbeat", {
                "batch_size": 5,
                "ai_provider": "github-models"
            }],
            id="agent_proposal_generator",
            replace_existing=True,
            misfire_grace_time=7200,
        )

        # Contract Agent (every hour)
        agent_scheduler.add_job(
            trigger_agent,
            IntervalTrigger(hours=1),
            args=["Contract", "/api/v1/agents/contract/heartbeat", {
                "batch_size": 10,
                "use_docusign": False
            }],
            id="agent_contract",
            replace_existing=True,
            misfire_grace_time=3600,
        )

        # Onboarding Agent (every 2 hours)
        agent_scheduler.add_job(
            trigger_agent,
            CronTrigger(hour="*/2", minute=30),
            args=["Onboarding", "/api/v1/agents/onboarding/heartbeat", {"batch_size": 10}],
            id="agent_onboarding",
            replace_existing=True,
            misfire_grace_time=7200,
        )

        agent_scheduler.start()
        logger.info("✅ Agent orchestration scheduler started (11 agents)")

    except ImportError:
        logger.info("ℹ️  Agent scheduler dependencies not available")
    except Exception as e:
        logger.warning("Agent scheduler failed to start: %s", e)

    # ── Start Pipeline Worker (autonomous prospect processing) ──
    pipeline_worker = None
    try:
        from api.services.pipeline_worker import start_pipeline_worker, stop_pipeline_worker, recover_all_bad_states
        # Run one-shot recovery on boot to fix any bad states
        recovery = await recover_all_bad_states()
        if recovery.get("total", 0) > 0:
            logger.info("🔧 Pipeline boot recovery: %s", recovery)
        # Start the continuous worker
        pipeline_worker = await start_pipeline_worker()
        logger.info("✅ Pipeline worker started")
    except Exception as e:
        logger.warning("Pipeline worker failed to start: %s", e)

    yield

    # Shutdown
    if pipeline_worker:
        from api.services.pipeline_worker import stop_pipeline_worker
        await stop_pipeline_worker()
    if agent_scheduler:
        logger.info("🤖 Shutting down agent scheduler...")
        agent_scheduler.shutdown(wait=False)
    if outreach_scheduler:
        outreach_scheduler.shutdown(wait=False)
    poller_task.cancel()
    try:
        await poller_task
    except asyncio.CancelledError:
        pass
    await close_db()
    logger.info("👋 Shutdown complete")


app = FastAPI(
    title="AjayaDesign Automation API",
    description=(
        "AI-powered website builder — generates, tests, and deploys "
        "production-ready client sites."
    ),
    version="2.0.0-python",
    lifespan=lifespan,
)

# CORS — allow admin dashboard on GitHub Pages and local dev
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router, prefix="/api/v1")

# Contract, Invoice, Email, Portfolio, and Activity routes
from api.routes.contracts import router as contract_router, invoice_router, email_router
from api.routes.portfolio import router as portfolio_router
from api.routes.activity import activity_router

app.include_router(contract_router, prefix="/api/v1")
app.include_router(invoice_router, prefix="/api/v1")
app.include_router(email_router, prefix="/api/v1")
app.include_router(portfolio_router, prefix="/api/v1")
app.include_router(activity_router, prefix="/api/v1")

# Quote routes
from api.routes.quotes import quote_router
app.include_router(quote_router, prefix="/api/v1")

# Outreach agent routes
from api.routes.outreach import outreach_router
app.include_router(outreach_router, prefix="/api/v1")

# Mass outreach routes (SMTP pool, import, verification)
from api.routes.mass_outreach import mass_router
app.include_router(mass_router, prefix="/api/v1")

# Paperclip agent heartbeat routes
from api.routes.agents import router as agents_router
app.include_router(agents_router, prefix="/api/v1")

# Stripe payment-link generator (client admin panels)
from api.routes.payments import payments_router
app.include_router(payments_router, prefix="/api/v1")


# ── Stripe Webhook Endpoint ──
from fastapi import Request as FastAPIRequest

@app.post("/api/v1/stripe/webhook", include_in_schema=False)
async def stripe_webhook(request: FastAPIRequest):
    """Handle Stripe checkout.session.completed events."""
    from api.services.stripe_webhook import (
        verify_stripe_signature,
        handle_checkout_completed,
    )

    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    # Verify signature if secret is configured
    if settings.stripe_webhook_secret:
        if not verify_stripe_signature(payload, sig_header, settings.stripe_webhook_secret):
            logger.warning("⚠️ Stripe webhook signature verification failed")
            return {"error": "Invalid signature"}, 400

    try:
        event = json.loads(payload)
    except Exception:
        return {"error": "Invalid JSON"}, 400

    event_type = event.get("type", "")
    logger.info(f"Stripe webhook: {event_type}")

    if event_type == "checkout.session.completed":
        session_data = event.get("data", {}).get("object", {})
        result = await handle_checkout_completed(session_data)
        logger.info(f"Stripe checkout processed: {result}")
        return {"status": "ok", "result": result}

    # Accept but ignore other event types
    return {"status": "ok", "event": event_type}


@app.get("/", include_in_schema=False)
async def root():
    return {
        "service": "AjayaDesign Automation API",
        "version": "2.0.0-python",
        "docs": "/docs",
    }
