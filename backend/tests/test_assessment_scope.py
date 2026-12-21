import asyncio
import json

import pytest

from services import assessment_scope as scope, slide_scope_rag as rag
from services.learning_sources import BankItem
from services.scoring_engine import ScoringEngine


def test_tax_comparison_uses_the_topic_across_slide_bullets():
    q=dict(question='Which statement is correct?',options={'A':'Partnerships pay no corporate income taxes.'},key='A')
    assert scope.prerequisite_supported(q,['Individual income (no corporate income taxes)', 'Partnership: two or more owners.'])
    assert not scope.prerequisite_supported(q,['Partnership: two or more owners.'])
    assert scope.prerequisite_supported(dict(question='Which business form combines pass-through taxation and limited liability?',options=None,key='LLC'), ['No corporate income taxes', 'Limited liability'])
    assert scope.prerequisite_supported(q,['partnerships pay no corporate income taxes.'])
    assert not scope.prerequisite_supported(dict(question='Which document sets corporate duration?',options=None,key='Articles of incorporation'),['corporations have perpetual life.'])


def test_missed_tax_comparison_gets_one_individual_review(monkeypatch):
    seen=[]
    async def chat(**kw):
        tasks=json.loads(kw['messages'][1]['content'])['items'];seen.append(len(tasks))
        return {'content':json.dumps({'reviews':[dict(id=t['id'],supported=len(tasks)==1 and 'partnerships' in t['question'],evidence=[dict(page=15,quote='no corporate income taxes')] if len(tasks)==1 and 'partnerships' in t['question'] else []) for t in tasks]})}
    monkeypatch.setattr(scope.HybridLLMHarness,'chat',chat)
    qs=[dict(slide_reference='Slide 15',prompt_markdown=q,correct_answer='A') for q in ('How are partnerships taxed?', 'Which document sets corporate duration?')]
    assert asyncio.run(scope.review_questions({'source_text':'--- SLIDE 15 ---\nIndividual income (no corporate income taxes)'},qs))==['Slide 15',None]
    assert seen==[2,1,1]


def test_rejected_question_gets_individual_evidence_review(monkeypatch):
    seen=[]
    async def chat(**kw):
        tasks=json.loads(kw['messages'][1]['content'])['items']; seen.append(len(tasks))
        rows=[]
        for task in tasks:
            supported=len(tasks)==1 and task['question'].startswith('Which asset')
            rows.append(dict(id=task['id'],supported=supported,
                             evidence=[dict(page=1,quote='Patents are intangible assets.') ] if supported else []))
        return {'content':json.dumps({'reviews':rows})}
    monkeypatch.setattr(scope.HybridLLMHarness,'chat',chat)
    section={'source_text':'--- SLIDE 1 ---\nPatents are intangible assets.'}
    questions=[
        dict(slide_reference='Slide 1',prompt_markdown='Which asset is intangible?',correct_answer='A'),
        dict(slide_reference='Slide 1',prompt_markdown='What is the filing deadline?',correct_answer='B'),
    ]
    assert asyncio.run(scope.review_questions(section,questions))==['Slide 1',None]
    assert seen==[2,1,1]


def test_malformed_audit_retries_only_audit_and_keeps_raw_quoted_evidence(monkeypatch):
    calls = []
    async def chat(**kwargs):
        data = json.loads(kwargs['messages'][1]['content'])
        calls.append(data)
        content = (
            '{"reviews":[{"id":0,"supported":true' if len(calls) == 1 else
            r'{"reviews":[{"id":0,"supported":true,"evidence":[{"page":1,"quote":"The label "NPV", means $\frac{1}{2}$."}]}]}'
        )
        return {'content': content}
    monkeypatch.setattr(scope.HybridLLMHarness, 'chat', chat)
    section = {'source_text': '--- SLIDE 1 ---\nThe label "NPV", means $\\frac{1}{2}$.'}
    q = dict(slide_reference='Slide 1', prompt_markdown='What does the example give?', correct_answer='One half')
    assert asyncio.run(scope.review_questions(section, [q])) == ['Slide 1']
    assert len(calls) == 2 and calls[0] == calls[1]


def test_review_validates_line_id_and_page_against_actual_source(monkeypatch):
    async def chat(**kwargs):
        return {'content': json.dumps({'reviews': [{'id': 0, 'supported': True, 'evidence': [{'page': 1, 'line': line}]}]})}
    monkeypatch.setattr(scope.HybridLLMHarness, 'chat', chat)
    section = {'source_text': '--- SLIDE 1 ---\nCash flows can go to or from the firm.'}
    question = dict(slide_reference='Slide 1', prompt_markdown='Identify an outflow.', correct_answer='Cash leaving the firm')
    for line, expected in [(1, 'Slide 1'), (2, None), (True, None)]:
        assert asyncio.run(scope.review_questions(section, [question])) == [expected]


def test_malformed_provider_mcq_json_still_generates_complete_paper(monkeypatch):
    section = dict(section_code='S', section_title='Valuation', slide_pages='Slide 1',
                   source_text='--- SLIDE 1 ---\nNet present value measures value after discounting.')
    blueprint = dict(total_points=1, distribution={
        kind: dict(count=int(kind == 'mcq'), points_each=1)
        for kind in ('mcq', 'short_answer', 'calculation')
    })
    monkeypatch.setitem(ScoringEngine.EXAM_BLUEPRINTS, 'section_quiz', blueprint)
    async def ready(): pass
    async def approve(sec, questions): return [sec['slide_pages']] * len(questions)
    async def provider(**kwargs):
        content = r'''{"questions":[{"section_code":"S","question_type":"mcq_single","core_concept_tag":"Valuation","slide_reference":"Slide 1","prompt_markdown":"What does "net present value", as a financial term, mean?","options":{"A":"value","B":"cost","C":"rate","D":"return","E":"risk"},"correct_answer":"A","max_points":1,"solution_explanation":"The phrase "net present value", describes value after discounting.","bank_id":null}]}'''
        return dict(content=content, provider_used='test', model_used='fixture')
    monkeypatch.setattr(rag, 'prepare_model_route', ready)
    monkeypatch.setattr(rag.HybridLLMHarness, 'chat', provider)
    monkeypatch.setattr(rag, 'review_questions', approve)
    paper = asyncio.run(rag.SlideScopeRAG.generate_scoped_assessment(
        'Course', 'Chapter', [section], mode='section_quiz'))
    assert len(paper['questions']) == 1
    assert paper['questions'][0]['prompt_markdown'] == 'What does "net present value", as a financial term, mean?'
    assert paper['questions'][0]['solution_explanation'] == 'The phrase "net present value", describes value after discounting.'


def test_review_requires_real_evidence_on_the_questions_own_page(monkeypatch):
    section = {'source_text':'--- SLIDE 1 ---\nOwners have limited liability.\n\n--- SLIDE 2 ---\nPartners share control.'}
    answers = [{'id':i,'supported':True,'evidence':[{'page':n,'quote':s}]} for i,(n,s) in enumerate([
        (1,'Owners have limited liability.'), (2,'Partners share control.'), (1,'Articles specify the share count.')])]
    calls=[]
    async def chat(**kwargs):
        tasks=json.loads(kwargs['messages'][1]['content'])['items']; calls.append(len(tasks))
        rows=answers if len(tasks)==3 else [dict(id=0,supported=False,evidence=[])]
        return {'content':json.dumps({'reviews':rows})}
    monkeypatch.setattr(scope.HybridLLMHarness,'chat',chat)
    q=dict(slide_reference='Slide 1',prompt_markdown='Practice',correct_answer='key')
    assert asyncio.run(scope.review_questions(section,[q]*3)) == ['Slide 1',None,None]
    assert calls == [3,1,1]
    answers.pop()
    with pytest.raises(ValueError): asyncio.run(scope.review_questions(section,[q]*3))


@pytest.mark.parametrize('mode',['section_quiz','mock_test','midterm','final'])
def test_rejected_same_heading_bank_item_replaced_and_rechecked(monkeypatch,mode):
    sec=dict(section_code='S',section_title='Corporate Firm',slide_pages='Slide 1',source_text='--- SLIDE 1 ---\nA corporation offers limited liability.')
    bank=BankItem('B1',1,'What do articles of incorporation specify?',list('ABCDE'),'A','Corporate Firm','mcq')
    bp=dict(distribution={k:dict(count=int(k=='mcq'),points_each=1) for k in ('mcq','short_answer','calculation')},total_points=1)
    monkeypatch.setitem(ScoringEngine.EXAM_BLUEPRINTS,mode,bp)
    monkeypatch.setattr(rag,'bank_items',lambda _: [bank]); checked=[]
    async def chat(**kwargs):
        data=json.loads(kwargs['messages'][1]['content']); prompt=data['items'][0]['question']; checked.append(prompt)
        ok='liability' in prompt
        return {'content':json.dumps({'reviews':[{'id':0,'supported':ok,'evidence':[{'page':1,'quote':'offers limited liability'}] if ok else []}]})}
    async def ready(): pass
    monkeypatch.setattr(scope,'prepare_model_route',ready); monkeypatch.setattr(scope.HybridLLMHarness,'chat',chat)
    async def generate(*args):
        prompt='What are bylaws?' if len(checked)==1 else 'Which form offers limited liability?'
        return [dict(question_type='mcq_single',prompt_markdown=prompt,options=dict(zip('ABCDE','abcde')),correct_answer='A',max_points=1)],'fake','fake'
    monkeypatch.setattr(rag.SlideScopeRAG,'_generate_question_batch',staticmethod(generate))
    paper=asyncio.run(rag.SlideScopeRAG.generate_scoped_assessment('Course','Chapter',[sec],mode,'bank'))
    assert checked == [bank.stem,'What are bylaws?','Which form offers limited liability?']
    assert not paper['testbank_used'] and paper['questions'][0]['slide_reference']=='Slide 1'
