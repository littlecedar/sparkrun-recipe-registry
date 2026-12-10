"""Unmanaged, read-only models over the factory schema.

These mirror the tables ``FactoryDB`` owns (``autofactory/db.py``).  They are
``managed = False`` and exist only so Django admin can inspect rows; every
``save()``/``delete()`` raises, foreign-key ids stay plain text columns, and
the ``factory`` alias is opened ``PRAGMA query_only = ON``.
"""

from __future__ import annotations

from django.db import models

_WRITE_ERROR = "factory.db is written only through FactoryDB"


class FactoryModel(models.Model):
    class Meta:
        abstract = True
        managed = False

    def save(self, *args, **kwargs):
        raise NotImplementedError(_WRITE_ERROR)

    def delete(self, *args, **kwargs):
        raise NotImplementedError(_WRITE_ERROR)


class Item(FactoryModel):
    id = models.TextField(primary_key=True)
    track = models.TextField()
    kind = models.TextField()
    title = models.TextField()
    model_repo = models.TextField()
    model_revision = models.TextField()
    runtime_name = models.TextField()
    target_lane = models.TextField()
    recipe_path = models.TextField()
    node_cost = models.IntegerField()
    tp = models.IntegerField()
    pp = models.IntegerField()
    memory_risky = models.IntegerField()
    license_status = models.TextField()
    priority_tier = models.IntegerField()
    estimate_h = models.FloatField()
    stage = models.TextField()
    status = models.TextField()
    retry_count = models.IntegerField()
    last_error_sig = models.TextField()
    next_retry_at = models.FloatField()
    pr_branch = models.TextField()
    pr_url = models.TextField()
    spec_json = models.TextField()
    fit_json = models.TextField()
    inclusion_json = models.TextField()
    version = models.IntegerField()
    created_at = models.TextField()
    updated_at = models.TextField()
    source = models.TextField()
    shipped_at = models.TextField()

    class Meta:
        managed = False
        db_table = "items"
        ordering = ("-updated_at",)


class Gate(FactoryModel):
    id = models.TextField(primary_key=True)
    item_id = models.TextField()
    gate_type = models.TextField()
    status = models.TextField()
    summary = models.TextField()
    details_json = models.TextField()
    requested_at = models.TextField()
    resolved_at = models.TextField()
    resolved_by = models.TextField()
    decision_note = models.TextField()

    class Meta:
        managed = False
        db_table = "gates"
        ordering = ("-requested_at",)


class Node(FactoryModel):
    node_id = models.TextField(primary_key=True)
    role = models.TextField()
    memory_gib = models.FloatField()
    health = models.TextField()
    mem_avail_pct = models.FloatField(null=True)
    beegfs_ok = models.IntegerField(null=True)
    running_containers_json = models.TextField()
    last_probed_at = models.TextField()

    class Meta:
        managed = False
        db_table = "nodes"
        ordering = ("-last_probed_at",)


class Lease(FactoryModel):
    id = models.TextField(primary_key=True)
    item_id = models.TextField(null=True)
    holder = models.TextField()
    purpose = models.TextField()
    node_ids_json = models.TextField()
    permanent = models.IntegerField()
    workload = models.TextField()
    reason = models.TextField()
    window_name = models.TextField()
    guardrail_proof_json = models.TextField()
    launch_meta_json = models.TextField()
    acquired_at = models.TextField()
    expires_at = models.FloatField(null=True)
    released_at = models.TextField()
    release_reason = models.TextField()

    class Meta:
        managed = False
        db_table = "leases"
        ordering = ("-acquired_at",)


class Receipt(FactoryModel):
    id = models.TextField(primary_key=True)
    item_id = models.TextField()
    stage_run_id = models.TextField(null=True)
    recipe_path = models.TextField()
    hosts_json = models.TextField()
    sparkrun_task_id = models.TextField()
    image_digest = models.TextField()
    model_revision = models.TextField()
    ttr_s = models.FloatField(null=True)
    boot_verdict = models.TextField()
    oom_verdict = models.TextField()
    measured = models.IntegerField()
    throughput_json = models.TextField()
    quality_json = models.TextField()
    metrics_status_json = models.TextField()
    serve_logs_json = models.TextField()
    overrides_json = models.TextField()
    receipt_dir = models.TextField()
    created_at = models.TextField()

    class Meta:
        managed = False
        db_table = "receipts"
        ordering = ("-created_at",)
