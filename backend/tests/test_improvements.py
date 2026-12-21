import asyncio
import contextlib
import io
import json
import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from database import STORAGE_DIR, SessionLocal
from models import (
    Chapter,
    ChapterSection,
    ExamSession,
    GenerationJob,
    QuestionRecord,
    WrongQuestionBank,
)
from routers import assessment as assessment_router
from routers import backup as backup_router
from routers import export as export_router
from services import model_json
from services.llm_harness import HybridLLMHarness
from services.model_json import ModelFormatError, parse_model_json
from services.scoring_engine import ScoringEngine
from services.slide_scope_rag import SlideScopeRAG
from services.vision_grader import VisionSolutionGrader


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color="white").save(buf, format="PNG")
    return buf.getvalue()


def _create_exam(db, chapter_id, section_id, *, q_type="calculation", image_path=None):
    exam = ExamSession(
        chapter_id=chapter_id,
        mode="section_quiz",
        status="in_progress",
        time_limit_minutes=30,
        grace_period_minutes=5,
        max_score=10.0,
    )
    db.add(exam)
    db.flush()
    q = QuestionRecord(
        session_id=exam.id,
        section_id=section_id,
        question_type=q_type,
        core_concept_tag="Tag",
        slide_reference="Slide 1",
        prompt_markdown="Compute 1+1.",
        correct_answer="2",
        max_points=10.0,
        handwritten_image_path=image_path,
    )
    db.add(q)
    db.commit()
    return exam.id, q.id


# --- 1. ingestion.py ---

def test_chapter_and_section_file_exists_flags(client, seeded):
    cid, [sec1, _] = seeded
    listed = client.get("/api/chapters").json()
    ch = next(item for item in listed if item["id"] == cid)
    assert ch["slide_file_exists"] is True
    assert ch["textbook_file_exists"] is False
    assert ch["testbank_file_exists"] is False

    detail = client.get(f"/api/chapters/{cid}").json()
    assert detail["slide_file_exists"] is True
    assert detail["textbook_file_exists"] is False
    assert detail["testbank_file_exists"] is False

    src = client.get(f"/api/chapters/{cid}/sections/{sec1}/sources").json()
    assert src["file_exists"] is True

    # Delete source slide on disk and verify flags flip to False
    (STORAGE_DIR / "uploads" / "test.md").unlink()
    listed_after = next(item for item in client.get("/api/chapters").json() if item["id"] == cid)
    assert listed_after["slide_file_exists"] is False
    assert client.get(f"/api/chapters/{cid}").json()["slide_file_exists"] is False
    assert client.get(f"/api/chapters/{cid}/sections/{sec1}/sources").json()["file_exists"] is False


def test_save_slide_transcription_missing_source_returns_400(client, seeded):
    cid, _ = seeded
    (STORAGE_DIR / "uploads" / "test.md").unlink()
    resp = client.put(f"/api/chapters/{cid}/transcription", json={"page": 1, "text": "Verified text"})
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Source slides are missing. Upload the lecture again."


@pytest.mark.parametrize("job_status", ["queued", "running"])
def test_delete_chapter_blocked_by_active_job(client, seeded, job_status):
    cid, _ = seeded
    with SessionLocal() as db:
        db.add(GenerationJob(id=f"job-{job_status}", chapter_id=cid, kind="notes", status=job_status))
        db.commit()
    resp = client.delete(f"/api/chapters/{cid}")
    assert resp.status_code == 409


def test_delete_chapter_unlinks_unreferenced_files_and_keeps_shared(client):
    uploads = STORAGE_DIR / "uploads"
    snaps = STORAGE_DIR / "handwritten_snaps"
    uploads.mkdir(parents=True, exist_ok=True)
    snaps.mkdir(parents=True, exist_ok=True)

    shared_slide = uploads / "shared_slide.md"
    only_textbook = uploads / "only_tb.md"
    only_bank = uploads / "only_bank.md"
    only_snap = snaps / "only_snap.png"
    shared_snap = snaps / "shared_snap.png"
    for f in (shared_slide, only_textbook, only_bank):
        f.write_text("content")
    for f in (only_snap, shared_snap):
        f.write_bytes(_png_bytes())

    with SessionLocal() as db:
        c1 = Chapter(
            course_name="C",
            chapter_title="Ch1",
            slide_file_path=f"/storage/uploads/{shared_slide.name}",
            textbook_file_path=f"/storage/uploads/{only_textbook.name}",
            testbank_file_path=f"/storage/uploads/{only_bank.name}",
        )
        c2 = Chapter(
            course_name="C",
            chapter_title="Ch2",
            slide_file_path=f"/storage/uploads/{shared_slide.name}",
        )
        db.add_all([c1, c2])
        db.flush()
        s1 = ChapterSection(chapter_id=c1.id, section_code="S1", section_title="T1", slide_pages="1")
        s2 = ChapterSection(chapter_id=c2.id, section_code="S1", section_title="T2", slide_pages="1")
        db.add_all([s1, s2])
        db.flush()
        _create_exam(db, c1.id, s1.id, image_path=str(only_snap))
        _create_exam(db, c1.id, s1.id, image_path=str(shared_snap))
        _create_exam(db, c2.id, s2.id, image_path=str(shared_snap))
        c1_id = c1.id

    resp = client.delete(f"/api/chapters/{c1_id}")
    assert resp.status_code == 200
    assert not only_textbook.exists()
    assert not only_bank.exists()
    assert not only_snap.exists()
    assert shared_slide.exists()
    assert shared_snap.exists()


def test_attach_testbank_unlinks_old_only_when_unreferenced(client):
    uploads = STORAGE_DIR / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    old_unique = uploads / "old_unique.md"
    old_shared = uploads / "old_shared.md"
    slide = uploads / "ch_slide.md"
    for f in (old_unique, old_shared, slide):
        f.write_text("Question 1")

    with SessionLocal() as db:
        c1 = Chapter(course_name="C", chapter_title="1", slide_file_path=f"/storage/uploads/{slide.name}",
                     testbank_file_path=f"/storage/uploads/{old_unique.name}")
        c2 = Chapter(course_name="C", chapter_title="2", slide_file_path=f"/storage/uploads/{slide.name}",
                     testbank_file_path=f"/storage/uploads/{old_shared.name}")
        c3 = Chapter(course_name="C", chapter_title="3", slide_file_path=f"/storage/uploads/{slide.name}",
                     testbank_file_path=f"/storage/uploads/{old_shared.name}")
        db.add_all([c1, c2, c3])
        db.commit()
        c1_id, c2_id = c1.id, c2.id

    r1 = client.post(f"/api/chapters/{c1_id}/upload-testbank",
                     files={"testbank_file": ("new1.md", b"New bank 1", "text/markdown")})
    assert r1.status_code == 200
    assert not old_unique.exists()

    r2 = client.post(f"/api/chapters/{c2_id}/upload-testbank",
                     files={"testbank_file": ("new2.md", b"New bank 2", "text/markdown")})
    assert r2.status_code == 200
    assert old_shared.exists()


# --- 2. assessment.py ---

def test_upload_solution_image_invalid_leaves_no_orphan(client, seeded):
    cid, [sec1, _] = seeded
    with SessionLocal() as db:
        sid, qid = _create_exam(db, cid, sec1)

    snaps = STORAGE_DIR / "handwritten_snaps"
    snaps.mkdir(parents=True, exist_ok=True)
    before = set(snaps.iterdir())

    resp = client.post(
        f"/api/assessments/{sid}/questions/{qid}/upload-image",
        files={"image_file": ("bad.png", b"not an image", "image/png")},
    )
    assert resp.status_code == 400
    assert set(snaps.iterdir()) == before

    # If link_finished_upload fails after writing, the file must be unlinked.
    with patch.object(assessment_router, "link_finished_upload", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            client.post(
                f"/api/assessments/{sid}/questions/{qid}/upload-image",
                files={"image_file": ("ok.png", _png_bytes(), "image/png")},
            )
    assert set(snaps.iterdir()) == before


def test_transcribe_solution_validates_path_and_maps_runtime_error(client, seeded, monkeypatch):
    cid, [sec1, _] = seeded
    outside = STORAGE_DIR / "outside.png"
    outside.write_bytes(_png_bytes())
    missing = STORAGE_DIR / "handwritten_snaps" / "missing.png"
    valid = STORAGE_DIR / "handwritten_snaps" / "valid.png"
    valid.parent.mkdir(parents=True, exist_ok=True)
    valid.write_bytes(_png_bytes())

    with SessionLocal() as db:
        sid1, qid_out = _create_exam(db, cid, sec1, image_path=str(outside))
        sid2, qid_miss = _create_exam(db, cid, sec1, image_path=str(missing))
        sid3, qid_ok = _create_exam(db, cid, sec1, image_path=str(valid))

    assert client.post(f"/api/assessments/{sid1}/questions/{qid_out}/transcribe").status_code == 404
    assert client.post(f"/api/assessments/{sid2}/questions/{qid_miss}/transcribe").status_code == 404

    async def fail_ocr(_path):
        raise RuntimeError("OCR down")

    monkeypatch.setattr(VisionSolutionGrader, "transcribe_handwritten_image", fail_ocr)
    resp = client.post(f"/api/assessments/{sid3}/questions/{qid_ok}/transcribe")
    assert resp.status_code == 503


def test_generate_assessment_rolls_back_on_post_begin_errors(client, seeded, monkeypatch):
    cid, [sec1, sec2] = seeded

    async def bad_coverage(**kwargs):
        return {
            "blueprint": ScoringEngine.EXAM_BLUEPRINTS["section_quiz"],
            "questions": [
                {
                    "section_code": f"D{cid}-S{sec1}",
                    "question_type": "mcq_single",
                    "core_concept_tag": "T",
                    "slide_reference": "1",
                    "prompt_markdown": "Q?",
                    "options": {k: k for k in "ABCDE"},
                    "correct_answer": "A",
                    "max_points": 2.0,
                }
            ],
            "provider_used": "mock",
            "model_used": "mock",
        }

    monkeypatch.setattr(SlideScopeRAG, "generate_scoped_assessment", bad_coverage)
    r1 = client.post(
        "/api/assessments/generate",
        json={"chapter_id": cid, "mode": "midterm", "section_ids": [sec1, sec2], "exam_pages": {str(sec1): "1", str(sec2): "2"}},
    )
    assert r1.status_code == 422

    async def unknown_section(**kwargs):
        return {
            "blueprint": ScoringEngine.EXAM_BLUEPRINTS["section_quiz"],
            "questions": [
                {
                    "section_code": "UNKNOWN",
                    "question_type": "mcq_single",
                    "core_concept_tag": "T",
                    "slide_reference": "1",
                    "prompt_markdown": "Q?",
                    "options": {k: k for k in "ABCDE"},
                    "correct_answer": "A",
                    "max_points": 2.0,
                }
            ],
            "provider_used": "mock",
            "model_used": "mock",
        }

    monkeypatch.setattr(SlideScopeRAG, "generate_scoped_assessment", unknown_section)
    r2 = client.post(
        "/api/assessments/generate",
        json={"chapter_id": cid, "mode": "section_quiz", "section_ids": [sec1]},
    )
    assert r2.status_code == 502

    with SessionLocal() as db:
        assert db.query(ExamSession).count() == 0


def test_parse_time_handles_aware_and_naive_timestamps():
    assert assessment_router.parse_time(None) is None
    aware = assessment_router.parse_time("2026-01-01T12:00:00+02:00")
    assert aware == datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
    naive = assessment_router.parse_time("2026-01-01T12:00:00")
    assert naive == datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


# --- 3. vision_grader.py & model_json.py ---

def test_model_json_prose_fence_trailing_commas_and_repair_guard(monkeypatch):
    # Single fenced ```json block surrounded by brief prose
    raw = 'Here is the result:\n```json\n{"score": 8.5, "note": "a, b",}\n```\nDone.'
    assert parse_model_json(raw) == {"score": 8.5, "note": "a, b"}

    # Trailing commas before ] and } outside strings; comma inside string untouched
    assert parse_model_json('{"items": [1, 2, ], "text": "keep, }",}') == {"items": [1, 2], "text": "keep, }"}

    # Multiple ```json blocks must not arbitrarily pick one
    with pytest.raises(ModelFormatError):
        parse_model_json('First:\n```json\n{"a": 1}\n```\nSecond:\n```json\n{"b": 2}\n```')

    # Guard secondary _repair_strings(valid_json=True) pass so valid parsed object is preserved
    monkeypatch.setattr(model_json, "_repair_strings", lambda *_args, **_kwargs: "{broken")
    assert parse_model_json('{"expr": "\\\\frac{1}{2}"}') == {"expr": "\\frac{1}{2}"}


def test_vision_grader_uses_parse_model_json(monkeypatch):
    async def good_chat(**kwargs):
        return {
            "content": 'Graded:\n```json\n{"score_awarded": 7.5, "step_breakdown": ["ok"], "error_diagnosis": "minor", "ai_feedback_and_solution": "$\\\\frac{1}{2}$",}\n```',
            "provider_used": "mock",
            "model_used": "mock",
        }

    monkeypatch.setattr(HybridLLMHarness, "chat", good_chat)
    res = asyncio.run(VisionSolutionGrader.grade_written_solution("Q", "A", 10.0, typed_answer="work"))
    assert res["score_awarded"] == 7.5

    async def bad_chat(**kwargs):
        return {"content": "not json at all", "provider_used": "mock", "model_used": "mock"}

    monkeypatch.setattr(HybridLLMHarness, "chat", bad_chat)
    with pytest.raises(ValueError, match="Invalid grading response"):
        asyncio.run(VisionSolutionGrader.grade_written_solution("Q", "A", 10.0, typed_answer="work"))


# --- 4. slide_scope_rag.py ---

def _base_mcq(options=None, q_type="mcq_single", answer="A"):
    return {
        "section_code": "S1",
        "question_type": q_type,
        "slide_reference": "1",
        "prompt_markdown": "Which option is right?",
        "options": options if options is not None else {k: f"Choice {k}" for k in "ABCDE"},
        "correct_answer": answer,
        "max_points": 2.0,
    }


def test_validate_questions_names_missing_extra_empty_and_missing_type():
    sections = [{"section_code": "S1", "slide_pages": "Slide 1"}]
    bp = {"distribution": {"mcq": {"count": 1, "points_each": 2.0}}, "total_points": 2.0}

    no_type = _base_mcq()
    no_type.pop("question_type")
    with pytest.raises(ValueError, match="Invalid question type"):
        SlideScopeRAG.validate_questions([no_type], bp, sections)

    with pytest.raises(ValueError, match=r"Missing option keys: E\."):
        SlideScopeRAG.validate_questions([_base_mcq(options={k: f"C{k}" for k in "ABCD"})], bp, sections)

    with pytest.raises(ValueError, match=r"Unexpected option keys: F\."):
        SlideScopeRAG.validate_questions([_base_mcq(options={k: f"C{k}" for k in "ABCDEF"})], bp, sections)

    opts_empty = {k: f"Choice {k}" for k in "ABCDE"}
    opts_empty["C"] = "   "
    with pytest.raises(ValueError, match=r"Option C is empty\."):
        SlideScopeRAG.validate_questions([_base_mcq(options=opts_empty)], bp, sections)


def test_bank_mcq_normalizes_internal_whitespace(monkeypatch):
    bank = STORAGE_DIR / "uploads" / "ws_bank.md"
    bank.parent.mkdir(parents=True, exist_ok=True)
    bank.write_text(
        "1. Which value equals two?\n"
        "A. One   point zero\n"
        "B. Two   point zero\n"
        "C. Three\n"
        "D. Four\n"
        "E. Five\n"
        "Answer: B\n"
    )
    sections = [{"id": 1, "section_code": "S1", "section_title": "Numbers", "slide_pages": "1",
                 "source_text": "--- SLIDE 1 ---\nTwo equals two point zero."}]

    # Force batch path by making it go through _generate_question_batch via a monkeypatched bank_items
    from services import learning_sources, slide_scope_rag as rag_mod

    item = learning_sources.BankItem(
        id="b1",
        page=1,
        stem="Which value equals two?",
        options=["One   point zero", "Two   point zero", "Three", "Four", "Five"],
        answer="not-a-letter-key-to-force-adapt",
        topic="Numbers",
        kind="mcq",
    )
    monkeypatch.setattr(rag_mod, "bank_items", lambda _p: [item])

    async def fake_batch(*args, **kwargs):
        return (
            [{
                "section_code": "S1",
                "question_type": "mcq_single",
                "core_concept_tag": "Numbers",
                "slide_reference": "1",
                "prompt_markdown": "Which value equals two?",
                "options": {
                    "A": "one point zero",
                    "B": "two point zero",
                    "C": "Three",
                    "D": "Four",
                    "E": "Five",
                },
                "correct_answer": "B",
                "max_points": 2.0,
                "solution_explanation": "Two.",
                "bank_id": "b1",
            }],
            "mock",
            "mock",
        )

    async def approve(_sec, qs):
        return ["1" for _ in qs]

    monkeypatch.setattr(SlideScopeRAG, "_generate_question_batch", fake_batch)
    monkeypatch.setattr(rag_mod, "review_questions", approve)
    monkeypatch.setattr(
        ScoringEngine,
        "EXAM_BLUEPRINTS",
        {
            **ScoringEngine.EXAM_BLUEPRINTS,
            "tiny": {
                "time_limit_minutes": 5,
                "grace_period_minutes": 1,
                "total_points": 2.0,
                "distribution": {
                    "mcq": {"count": 1, "points_each": 2.0},
                    "short_answer": {"count": 0, "points_each": 4.0},
                    "calculation": {"count": 0, "points_each": 6.0},
                },
            },
        },
    )
    res = asyncio.run(SlideScopeRAG.generate_scoped_assessment("C", "Ch", sections, mode="tiny", testbank_file_path=bank))
    assert res["testbank_used"] is True


# --- 5. backup.py ---

def test_backup_uses_closing_and_zipfile_context(client, seeded, monkeypatch):
    closed_conns = 0
    real_closing = contextlib.closing

    @contextlib.contextmanager
    def tracking_closing(obj):
        nonlocal closed_conns
        try:
            with real_closing(obj) as resource:
                yield resource
        finally:
            if isinstance(obj, sqlite3.Connection):
                closed_conns += 1

    monkeypatch.setattr(backup_router, "closing", tracking_closing)
    data = backup_router.make_backup()
    assert closed_conns == 2

    zips = []
    real_zip = zipfile.ZipFile

    class TrackingZip(real_zip):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.was_closed = False
            zips.append(self)

        def close(self):
            self.was_closed = True
            return super().close()

    monkeypatch.setattr(backup_router.zipfile, "ZipFile", TrackingZip)
    closed_conns = 0
    resp = client.post("/api/backup/restore", files={"backup": ("backup.zip", data, "application/zip")})
    assert resp.status_code == 200
    assert closed_conns == 5  # 1 validate + 2 make_backup(before) + 2 restore
    assert all(z.was_closed for z in zips)


# --- 6. wrong_bank.py ---

def test_mutate_wrong_question_error_handling_and_graduation(client, seeded, monkeypatch):
    cid, [sec1, _] = seeded
    with SessionLocal() as db:
        item = WrongQuestionBank(
            chapter_id=cid,
            section_id=sec1,
            question_type="mcq_single",
            core_concept_tag="Tag",
            slide_reference="1",
            prompt_markdown="Original?",
            options_json=json.dumps({k: k for k in "ABCDE"}),
            correct_answer="A",
            user_wrong_answer="B",
            consecutive_correct_count=2,
            status="active",
        )
        db.add(item)
        db.commit()
        wid = item.id

    async def bad_format(_q):
        raise ModelFormatError("bad format")

    monkeypatch.setattr(SlideScopeRAG, "mutate_wrong_question", bad_format)
    r502 = client.post(f"/api/wrong-bank/{wid}/mutate")
    assert r502.status_code == 502
    assert "original question preserved" in r502.json()["detail"].lower()

    async def provider_down(_q):
        raise RuntimeError("boom")

    monkeypatch.setattr(SlideScopeRAG, "mutate_wrong_question", provider_down)
    r503 = client.post(f"/api/wrong-bank/{wid}/mutate")
    assert r503.status_code == 503
    assert "original question preserved" in r503.json()["detail"].lower()

    with SessionLocal() as db:
        assert db.get(WrongQuestionBank, wid).prompt_markdown == "Original?"

    # Graduation path works cleanly without dead graduated_at attribute
    grad = client.post(f"/api/wrong-bank/{wid}/attempt", json={"user_answer": "A"})
    assert grad.status_code == 200
    assert grad.json()["status"] == "graduated"


# --- 7. export.py ---

def test_export_pdf_failures_return_503_and_filename_uses_validated_ids(client, seeded, monkeypatch):
    cid, [sec1, sec2] = seeded
    with SessionLocal() as db:
        sid, _ = _create_exam(db, cid, sec1)

    async def pdf_timeout(_doc):
        raise TimeoutError("timed out")

    monkeypatch.setattr(export_router, "render_pdf", pdf_timeout)
    expected = "PDF export is unavailable. Download Markdown or LaTeX instead, or retry."
    for url, params in (
        (f"/api/export/chapter/{cid}", {"fmt": "pdf", "section_ids": str(sec1)}),
        (f"/api/export/exam/{sid}", {"fmt": "pdf", "include_solutions": "false"}),
        (f"/api/export/wrong-bank/{cid}", {"fmt": "pdf"}),
    ):
        resp = client.get(url, params=params)
        assert resp.status_code == 503
        assert resp.json()["detail"] == expected

    md_resp = client.get(f"/api/export/chapter/{cid}", params={"fmt": "md", "section_ids": f" {sec1} , {sec2} "})
    assert md_resp.status_code == 200
    assert md_resp.headers["content-disposition"] == f'attachment; filename="chapter_{cid}_sections_{sec1}_{sec2}_notes.md"'
