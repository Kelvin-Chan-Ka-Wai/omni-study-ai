"""Exercise paper selection and history in an isolated database, without model calls."""
import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import pytest

from database import SessionLocal
from models import Chapter, ChapterSection, ExamSession, QuestionRecord, QuestionSource, WrongQuestionBank
from services import slide_scope_rag as rag
from services.learning_sources import BankItem
from services.question_history import QuestionHistory, identity
from services.scoring_engine import ScoringEngine
from services.generation_pacing import ASSESSMENT_GENERATION_SECONDS
from services.model_json import ModelFormatError, parse_model_json
from services.study_math import normalize_study_math


def blueprint(kind):
    return {'total_points': 1, 'time_limit_minutes': 20, 'grace_period_minutes': 5,
            'distribution': {k: {'count': int(k == kind), 'points_each': 1} for k in ('mcq', 'short_answer', 'calculation')}}


def original(prompt):
    return {'question_type': 'short_answer', 'prompt_markdown': prompt, 'correct_answer': 'Example solution',
            'core_concept_tag': 'Topic', 'section_code': 'Section 1', 'slide_reference': 'Slide 1', 'max_points': 1}


def test_model_json_repair_keeps_embedded_quotes_and_latex():
    raw = r'''{"questions":[{"prompt_markdown":"When a firm says "raise capital," how does $\text{debt}$ affect it?","solution_explanation":"Use $\frac{1}{2}$."}]}'''
    parsed = rag.SlideScopeRAG._clean_json_response(raw)
    assert parsed['questions'][0]['prompt_markdown'] == r'When a firm says "raise capital," how does $\text{debt}$ affect it?'
    assert parsed['questions'][0]['solution_explanation'] == r'Use $\frac{1}{2}$.'


def test_model_json_repair_handles_quoted_phrase_before_comma():
    raw = r'''{"questions":[{"prompt_markdown":"What does "net present value", as a term, mean?","solution_explanation":"It is a quoted phrase, then explanation."}]}'''
    parsed = rag.SlideScopeRAG._clean_json_response(raw)
    assert parsed['questions'][0]['prompt_markdown'] == 'What does "net present value", as a term, mean?'


def test_model_json_repair_keeps_colon_inside_quoted_question_text():
    raw = r'''{"questions":[{"prompt_markdown":"What does "NPV": mean in this context?","solution_explanation":"The label "NPV": is an acronym."}]}'''
    parsed = rag.SlideScopeRAG._clean_json_response(raw)
    assert parsed['questions'][0]['prompt_markdown'] == 'What does "NPV": mean in this context?'
    assert parsed['questions'][0]['solution_explanation'] == 'The label "NPV": is an acronym.'


def test_structured_text_preserves_tex_commands_fences_newlines_and_currency():
    raw = r'{"question":"The price is $200{,}000 and $x = \frac{1}{2} + \nabla f$.", "raw":"`raw {text}`", "lines":"First\nSecond"}'
    reply = parse_model_json('```json\n' + raw + '\n```')
    assert reply['lines'] == 'First\nSecond' and reply['raw'] == '`raw {text}`'
    assert normalize_study_math(reply['question']) == r'The price is \$200,000 and $x = \frac{1}{2} + \nabla f$.'
    with pytest.raises(ModelFormatError, match='malformed structured data'):
        parse_model_json(raw[:-1])


def generate(client, seeded, mode):
    cid, sections = seeded
    return client.post('/api/assessments/generate', json={'chapter_id': cid, 'mode': mode, 'section_ids': [sections[0]]})


def test_bank_priority_then_retry_and_never_save_repeats(client, seeded, monkeypatch):
    async def approved(section, rows): return [section['slide_pages']] * len(rows)
    monkeypatch.setattr(rag, 'review_questions', approved)
    stems = ['How does a deposit change the current balance?', 'Why might bondholders prefer a secured claim?']
    bank = [BankItem(str(i), 1, stem, list('ABCDE'), 'A', 'Topic 1', 'mcq') for i, stem in enumerate(stems)]
    with SessionLocal() as db:
        ch = db.get(Chapter, seeded[0]); ch.testbank_file_path = ch.slide_file_path; db.commit()
    monkeypatch.setattr(rag, 'bank_items', lambda path: bank)
    for mode in ('section_quiz', 'mock_test', 'midterm', 'final'):
        monkeypatch.setitem(ScoringEngine.EXAM_BLUEPRINTS, mode, blueprint('mcq' if mode == 'section_quiz' else 'short_answer'))
    first = generate(client, seeded, 'section_quiz'); assert first.status_code == 200, first.text
    first_stem = first.json()['questions'][0]['prompt_markdown']
    second = generate(client, seeded, 'mock_test'); assert second.status_code == 200, second.text
    adapted = second.json()['questions'][0]; assert adapted['prompt_markdown'].startswith(next(s for s in stems if s != first_stem))
    assert adapted['testbank_reference'] and '_source' not in adapted
    seen = []
    async def model(*args):
        seen.append(1)
        return [original('Trace the impact of seasonal inventory.' if len(seen) == 2 else first_stem)], 'offline', 'test'
    monkeypatch.setattr(rag.SlideScopeRAG, '_generate_question_batch', staticmethod(model))
    third = generate(client, seeded, 'midterm'); assert third.status_code == 200, third.text
    assert not third.json()['questions'][0]['testbank_reference'] and len(seen) == 2
    fourth = generate(client, seeded, 'final'); assert fourth.status_code == 422 and 'unused questions' in fourth.text
    with SessionLocal() as db:
        assert db.query(ExamSession).count() == 3 and db.query(QuestionSource).count() == 2
        assert QuestionHistory.load(db, '  TEST   course ').contains(identity(first_stem))
        assert not QuestionHistory.load(db, 'Another course').contains(identity(first_stem))


def test_assessment_generation_timeout_saves_no_paper(client, seeded, monkeypatch):
    limit = 0.01
    monkeypatch.setitem(ASSESSMENT_GENERATION_SECONDS, 'section_quiz', limit)

    async def stalled(**kwargs):
        await asyncio.sleep(1)

    monkeypatch.setattr(rag.SlideScopeRAG, 'generate_scoped_assessment', staticmethod(stalled))
    cid, sections = seeded
    response = client.post('/api/jobs', json={
        'kind': 'assessment', 'chapter_id': cid, 'mode': 'section_quiz', 'section_ids': [sections[0]],
    })
    assert response.status_code == 200, response.text
    for _ in range(50):
        state = client.get('/api/jobs/' + response.json()['job_id']).json()
        if state['status'] not in ('queued', 'running'):
            break
        time.sleep(.01)
    assert state['status'] == 'failed'
    assert f'{limit}-second time limit' in state['message']
    with SessionLocal() as db:
        assert db.query(ExamSession).count() == 0


def test_assessment_correct_answers_advance_and_graduate_wrong_bank_entry(seeded):
    chapter_id, section_ids = seeded
    with SessionLocal() as db:
        entry = WrongQuestionBank(chapter_id=chapter_id, section_id=section_ids[0],
                                  question_type='mcq_single', core_concept_tag='Topic 1',
                                  prompt_markdown='Which financing choice reduces taxable income through interest deductions?',
                                  correct_answer='A', status='active', consecutive_correct_count=0)
        db.add(entry); db.flush()
        for expected in (1, 2, 3):
            question = QuestionRecord(session_id=1, section_id=section_ids[0], question_type='mcq_single',
                                      core_concept_tag='Topic 1', prompt_markdown=entry.prompt_markdown,
                                      correct_answer='A', user_answer='A', score_awarded=1, max_points=1)
            ScoringEngine.sync_wrong_question_bank(db, chapter_id, question, commit=False)
            db.refresh(entry)
            assert entry.consecutive_correct_count == expected
        assert entry.status == 'graduated'
        assert db.query(WrongQuestionBank).filter_by(status='active').count() == 0
        assert db.query(WrongQuestionBank).filter_by(status='graduated').count() == 1


def test_identity_variants_and_legacy_unresolved_pages():
    opts = ['liability', 'asset', 'claim', 'stock', 'bond']
    stem = 'Which of the following statements is correct?'
    assert identity(stem, opts) == identity('3. '+stem+' (Select all that apply)', opts[::-1])
    assert identity(stem, opts) == identity(stem+'\n\n'+'\n'.join(f'{c}. {v}' for c,v in zip('ABCDE',opts))+'\n\nState your answer in words and explain why it is correct.')
    assert identity(stem, opts) != identity(stem, ['up', 'down'])
    pool = QuestionHistory(); pool.legacy[1] = [identity('An untraceable adapted problem')]; pool.legacy[2] = [identity('Define liquidity.')]
    bank = [BankItem('A',1,'Which claim is senior?', [], '', '', ''), BankItem('B',2,'What is liquidity?', [], '', '', '')]
    assert pool.untraceable_pages(bank) == {1}


def test_concurrent_generation_cannot_save_the_same_question(client, seeded, monkeypatch):
    barrier = threading.Barrier(2)
    async def simultaneous(**kwargs):
        await asyncio.to_thread(barrier.wait, 4)
        return {'questions': [original('Describe a permanent change in demand.')], 'blueprint': blueprint('short_answer'),
                'provider_used': 'offline', 'model_used': 'test'}
    monkeypatch.setattr(rag.SlideScopeRAG, 'generate_scoped_assessment', staticmethod(simultaneous))
    with ThreadPoolExecutor(2) as threads:
        replies = list(threads.map(lambda mode: generate(client,seeded,mode), ('final','section_quiz')))
    assert sorted(r.status_code for r in replies) == [200,409]
    with SessionLocal() as db:
        assert db.query(QuestionRecord).count() == db.query(ExamSession).count() == 1


def test_study_history_draft_coverage_and_original_section_labels(client, seeded, monkeypatch):
    a, b = seeded[1]
    async def paper(**kwargs):
        return {'questions': [original('Explain cash reserves.'), original('Define equity.')], 'blueprint': blueprint('short_answer'),
                'provider_used': 'offline', 'model_used': 'test'}
    monkeypatch.setattr(rag.SlideScopeRAG, 'generate_scoped_assessment', staticmethod(paper))
    gen = client.post('/api/assessments/generate',json={'chapter_id':seeded[0], 'mode':'mock_test', 'section_ids':[a,b]}).json()
    with SessionLocal() as db:
        h = db.get(ExamSession,gen['session_id']); h.draft_json = json.dumps([{'question_id':gen['questions'][1]['id'], 'corrected_transcription':'A handwritten answer'}]); s = db.get(ChapterSection,a); s.section_title = 'Different title now'; s.is_archived = True; db.commit()
    rows = client.get(f'/api/chapters/{seeded[0]}').json()['study_history'][0]['sections']
    assert [(s['id'], s['section_title'],s['slide_pages'],s['answered_count'],s['question_count']) for s in rows] == [(a,'Topic 1','Slide 1',1,2),(b,'Topic 2','Slide 2',0,0)]


def test_old_completed_attempt_uses_question_links_not_current_selection(client, seeded):
    a,b = seeded[1]
    with SessionLocal() as db:
        h = ExamSession(chapter_id=seeded[0], mode='section_quiz', status='completed'); db.add(h); db.flush()
        for sid, answer in [(b,'A'),(b,'(No answer submitted)'),(a,'[]')]:
            db.add(QuestionRecord(session_id=h.id, section_id=sid, question_type='short_answer', core_concept_tag='old', prompt_markdown='Legacy question', correct_answer='Example', user_answer=answer, max_points=1))
        db.get(ChapterSection,b).is_archived=True; db.commit()
    rows = client.get(f'/api/chapters/{seeded[0]}').json()['study_history'][0]['sections']
    assert {s['id']:(s['answered_count'], s['question_count']) for s in rows} == {a:(0,1), b:(1,2)}
