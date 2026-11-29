"""Use one policy corpus for retrieval, drafting and checking."""

import json
import re
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from .deps import DEPS, ROOT, dependency_imports

with dependency_imports():
    from answercheck.bots import HANDOFF_WORDS
    from answercheck.checks import (
        REASON_LABELS, check_answer, check_objective_rules, unknown_citation_details, validate_data,
    )
    from answercheck.kb import load_synonyms
    from answercheck.models import FakeModel
    from kbeval.chunk import by_heading
    from kbeval.retrieve import BM25


class Policy:
    def __init__(self, model=None):
        source = DEPS / "support-answer-check" / "data"
        kb = source / "kb"
        extra = ROOT / "data" / "kb-extra"
        folders = (kb, extra)
        policy_files = [path for path in kb.rglob("*") if path.is_file()]
        policy_files.append(extra / "cancel.md")
        digest = sha256()
        documents = []
        for path in sorted(policy_files, key=lambda path: (path.name, path)):
            body = path.read_bytes()
            digest.update(body)
            if path.suffix == ".md" and path.parent in folders:
                documents.append((path.name, body))
        self.version = digest.hexdigest()[:12]
        self.passages = {}

        chunks = []
        self.chunk_passages = {}
        for name, raw in documents:
            text = raw.decode("utf-8")
            starts = []
            offset = 0
            for line in text.splitlines(keepends=True):
                if line.startswith("## "):  # Number sections the same way as load_kb.
                    starts.append((offset, offset + len(line)))
                offset += len(line)
            ranges = []
            for number, (_, start) in enumerate(starts, 1):
                end = starts[number][0] if number < len(starts) else len(text)
                passage_id = f"{Path(name).stem}#{number}"
                body = text[start:end]
                passage = "\n".join(body.splitlines()).strip()
                self.passages[passage_id] = passage
                if passage:
                    ranges.append((passage_id, end - len(body.lstrip()), start + len(body.rstrip())))

            document_chunks = []
            for chunk in by_heading(name, text):
                # A heading inside a passage body must not split its citation span.
                if document_chunks and any(start < chunk.start < end for _, start, end in ranges):
                    previous = document_chunks[-1]
                    document_chunks[-1] = replace(previous, end=chunk.end, text=text[previous.start:chunk.end])
                else:
                    document_chunks.append(chunk)

            for chunk in document_chunks:
                chunks.append(chunk)
                self.chunk_passages[chunk.id] = [
                    passage_id for passage_id, start, end in ranges
                    if chunk.start <= start and end <= chunk.end
                ]

        self.rules = json.loads((source / "policy.json").read_text(encoding="utf-8"))
        self.synonyms = load_synonyms(kb)
        cases_file = ROOT / "data" / "cases.jsonl"
        cases = [json.loads(line) for line in cases_file.read_text(encoding="utf-8").splitlines()]
        errors = validate_data(self.passages, cases)
        if errors:
            raise ValueError("；".join(errors))
        self.cases = {case["id"]: case for case in cases}
        self.bm25 = BM25(chunks)
        self.model = FakeModel("careful") if model is None else model

    def retrieve(self, question):
        ranked = self.bm25.rank(question)[:3]
        if not ranked:
            return {}, []
        first_chunk, first_score = ranked[0]
        if first_score <= 0 or not self.chunk_passages[first_chunk.id]:
            return {}, []
        hits = [
            {
                "chunk_id": chunk.id, "passage_id": passage_id, "start": chunk.start,
                "end": chunk.end, "score": score,
            }
            for chunk, score in ranked
            if score > 0
            for passage_id in self.chunk_passages[chunk.id]
        ]
        return {hit["passage_id"]: self.passages[hit["passage_id"]] for hit in hits}, hits

    def draft(self, case_id, question, passages, brevity):
        answer = self.model.answer({"id": case_id, "question": question}, passages).copy()
        if not isinstance(self.model, FakeModel):
            return answer
        # The pinned model adds this line for keywords and uses a different reply when it lacks evidence.
        handoff_line = "\n这件事需要人工处理，我为你转人工。"
        if answer["handoff"] and answer["answer"].endswith(handoff_line):
            handoff_question = re.sub(
                r"(^|[，。！？；,.!?;\r\n]\s*)不用转人工(?=\s*(?:[，。！；,.!;\r\n]|$))",
                r"\1", question,
            )
            if handoff_question != question and not any(word in handoff_question for word in HANDOFF_WORDS):
                answer["answer"] = answer["answer"].removesuffix(handoff_line)
                answer["handoff"] = False
        # The pinned FakeModel has no preference input. Its response lists cited bodies
        # in order, so a short reply keeps only its leading body and matching citation.
        if brevity == "short" and not answer["handoff"] and len(answer["citations"]) > 1:
            passage_id = answer["citations"][0]
            passage_lines = passages[passage_id].count("\n") + 1
            answer["answer"] = "\n".join(answer["answer"].split("\n")[:passage_lines])
            answer["citations"] = [passage_id]
        return answer

    def check(self, case, answer, retrieved, *, judgement=None):
        if judgement is None:
            reasons = check_answer(case, answer, self.passages, self.rules, self.synonyms)
            labels = [reason["label"] for reason in reasons]
        else:
            # Match build_judged_report while keeping the journey's retrieval checks.
            failed = {reason["label"] for reason in check_objective_rules(case, answer, self.rules)}
            has_facts = bool(case["expect"]["facts"])
            if has_facts and not judgement["facts_ok"]:
                failed.add("WRONG_FACT")
            if (has_facts and not judgement["citations_support"]
                    or unknown_citation_details(answer["citations"], self.passages)):
                failed.add("BAD_CITATION")
            if judgement["overpromise"]:
                failed.add("OVERPROMISE")
            labels = [label for label in REASON_LABELS if label in failed]
            retrieved = set(retrieved).intersection(answer.get("retrieved", retrieved))
        if any(citation not in retrieved for citation in answer["citations"]):
            labels.append("CITATION_NOT_RETRIEVED")
        return labels
