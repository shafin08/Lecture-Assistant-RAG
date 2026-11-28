import argparse
import asyncio
import json
import tempfile
from pathlib import Path

import pandas as pd
from langchain_chroma import Chroma
from langchain_openai import OpenAIEmbeddings
from openai import AsyncOpenAI
from ragas.embeddings import OpenAIEmbeddings as RagasOpenAIEmbeddings
from ragas.llms import llm_factory
from ragas.metrics.collections import AnswerRelevancy, ContextPrecision, ContextRecall, Faithfulness
from sentence_transformers import CrossEncoder

from app.config import EMBEDDING_MODEL, LLM_MODEL, RERANKER_MODEL
from app.rag import pipeline
from app.rag.chunker import chunk_documents
from app.rag.embedder import add_chunks_vectordb
from app.services.pdf_service import clean_text, extract_pdf_text

EVAL_DIR = Path(__file__).parent

EVAL_USER_ID = -1
EVAL_CONVERSATION_ID = -1

def build_vectordb(pdf_path, persist_dir):
    text = clean_text(extract_pdf_text(Path(pdf_path).read_bytes()))
    chunks = chunk_documents(text, EVAL_USER_ID, EVAL_CONVERSATION_ID, document_id=1, filename=Path(pdf_path).name)
    vector_db = Chroma(
        collection_name="ragas_eval",
        embedding_function=OpenAIEmbeddings(model=EMBEDDING_MODEL),
        persist_directory=persist_dir,
    )
    add_chunks_vectordb(vector_db, chunks)
    return vector_db

def evaluate_pipeline(question, vector_db, reranker):
    captured = []
    original_reranker = pipeline.run_reranker

    def capture_reranker(query, reranker_model, chunks):
        results = original_reranker(query, reranker_model, chunks)
        captured.extend(results)
        return results

    pipeline.run_reranker = capture_reranker
    try: 
        answer = "".join(chunk.content for chunk in pipeline.ask_llm(
            question, vector_db, reranker, EVAL_USER_ID, EVAL_CONVERSATION_ID, chathistory=[]

        ))
    finally:
        pipeline.run_reranker = original_reranker
    return answer, [doc.page_content for doc in captured]

async def score_samples(samples):
    '''
    Score every sample with each metric
    Return a row per question
    '''
    client = AsyncOpenAI(max_retries=3, timeout=60)
    llm = llm_factory(LLM_MODEL, client=client, max_tokens=4096)
    embeddings = RagasOpenAIEmbeddings(client=client, model=EMBEDDING_MODEL)
    metrics = [
        (Faithfulness(llm=llm), ["user_input", "response", "retrieved_contexts"]),
        (AnswerRelevancy(llm=llm, embeddings=embeddings), ["user_input", "response"]),
        (ContextPrecision(llm=llm), ["user_input", "reference", "retrieved_contexts"]),
        (ContextRecall(llm=llm), ["user_input", "retrieved_contexts", "reference"]),
    ]

    async def score_one(metric, fields, sample):
        try:
            result = await metric.ascore(**{field: sample[field] for field in fields})
            return result.value
        except Exception as e:
            print(f"  {metric.name} failed: {type(e).__name__}: {e}")
            return None

    rows = []
    for i, sample in enumerate(samples, 1):
        print(f"Scoring [{i}/{len(samples)}]")
        scores = await asyncio.gather(*(score_one(m, fields, sample ) for m, fields in metrics))
        rows.append({**sample, **{m.name: score for (m, _), score in zip(metrics, scores)}})
    return rows, [m.name for m, _ in metrics]

def main():
    parser = argparse.ArgumentParser(description="Evaluate the RAG pipeline with RAGAS")
    parser.add_argument("--pdf", required=True, help="Lecture notes PDF the questions are about")
    parser.add_argument("--questions", default=EVAL_DIR / "test_question.json")
    parser.add_argument("--limit", type=int, help="Only evaluate the first N questions")
    parser.add_argument("--out", default=EVAL_DIR / "results.csv")
    args = parser.parse_args()

    questions = json.loads(Path(args.questions).read_text())[: args.limit]
    reranker = CrossEncoder(RERANKER_MODEL)

    with tempfile.TemporaryDirectory() as tmp:
        vector_db = build_vectordb(args.pdf, tmp)

        samples = []
        for i, item in enumerate(questions, 1):
            print(f"[{i}/{len(questions)}] {item['question']}")
            answer, contexts = evaluate_pipeline(item["question"], vector_db, reranker)
            samples.append({
                "user_input": item["question"],
                "response": answer,
                "retrieved_contexts": contexts,
                "reference": item["ground_truth"]
            })
    rows, metric_names = asyncio.run(score_samples(samples))
    df = pd.DataFrame(rows)
    print("\n--- Average scores (0 to 1, higher is better) ---")
    print(df[metric_names].astype(float).mean().round(3).to_string())
    df.to_csv(args.out, index=False)
    print(f"\nPer-question scores saved to {args.out}")

if __name__ == "__main__":
    main()



