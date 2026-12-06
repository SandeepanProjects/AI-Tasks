import asyncio
import time
import structlog
from typing import TypedDict, Any
from langgraph.graph import StateGraph, START, END
from langgraph.types import interrupt
from app.agents.planner import Planner
from app.agents.supervisor import Supervisor
from app.agents.specialists import (
    PerformanceAgent,
    RiskAgent,
    FeesAgent,
    PolicyResearchAgent,
)
from app.agents.evaluator import evaluate
from app.domain.schemas import AgentInput
from app.guardrails import validate
from app.config import settings

log = structlog.get_logger(__name__)


class State(TypedDict, total=False):
    review_id: str
    tenant_id: str
    statement: str
    policies: list
    tasks: list
    task_status: dict
    outputs: dict
    errors: list
    step_count: int
    max_steps: int
    max_reworks: int
    rework: int
    evaluation: dict
    findings: list
    final_result: dict
    status: str
    guardrail_passed: bool
    human_decision: dict


class Workflow:
    def __init__(self, policy_loader, checkpointer, deep_agent_executor=None):
        self.loader = policy_loader
        # Optional Deep Agents execution layer; LangGraph remains the durable supervisor.
        self.deep_agent_executor = deep_agent_executor
        self.max_steps = settings.max_agent_steps
        self.max_reworks = settings.max_evaluation_reworks
        self.agents = {
            a.name: a
            for a in (
                PerformanceAgent(),
                RiskAgent(),
                FeesAgent(),
                PolicyResearchAgent(),
            )
        }
        g = StateGraph(State)
        for name, fn in [
            ("retrieve", self.retrieve),
            ("plan", self.plan),
            ("dispatch", self.dispatch),
            ("prepare_rework", self.prepare_rework),
            ("evaluate", self.eval),
            ("guardrails", self.guardrails),
            ("human", self.human),
            ("failed", self.failed),
        ]:
            g.add_node(name, self._instrument_node(name, fn))
        g.add_edge(START, "retrieve")
        g.add_edge("retrieve", "plan")
        g.add_edge("plan", "dispatch")
        g.add_conditional_edges(
            "dispatch",
            self.after_dispatch,
            {"evaluate": "evaluate", "failed": "failed"},
        )
        g.add_conditional_edges(
            "evaluate",
            self.after_eval,
            {"guardrails": "guardrails", "rework": "prepare_rework", "failed": "failed"},
        )
        g.add_conditional_edges(
            "guardrails", self.after_guardrails, {"human": "human", "failed": "failed"}
        )
        g.add_edge("prepare_rework", "dispatch")
        g.add_edge("human", END)
        g.add_edge("failed", END)
        self.graph = g.compile(checkpointer=checkpointer)

    @staticmethod
    def _instrument_node(node_name, fn):
        async def wrapped(state):
            started = time.perf_counter()
            review_id = state.get("review_id")
            tenant_id = state.get("tenant_id")
            try:
                from opentelemetry import trace
                span_context = trace.get_tracer("financial-compliance-langgraph").start_as_current_span(
                    f"langgraph.{node_name}"
                )
            except ImportError:
                from contextlib import nullcontext
                span_context = nullcontext()
            log.info("langgraph_node_started", node=node_name, review_id=review_id,
                     tenant_id=tenant_id)
            try:
                with span_context as span:
                    if span is not None and hasattr(span, "set_attribute"):
                        span.set_attribute("langgraph.node", node_name)
                        if review_id:
                            span.set_attribute("review.id", review_id)
                        if tenant_id:
                            span.set_attribute("tenant.id", tenant_id)
                    result = await fn(state)
                log.info("langgraph_node_completed", node=node_name, review_id=review_id,
                         duration_ms=round((time.perf_counter()-started)*1000, 2))
                return result
            except Exception:
                log.exception("langgraph_node_failed", node=node_name, review_id=review_id,
                              duration_ms=round((time.perf_counter()-started)*1000, 2))
                raise
        return wrapped

    async def retrieve(self, s):
        policies = await self.loader(s["tenant_id"], s["statement"])
        return {
            "policies": policies,
            "step_count": 0,
            "rework": 0,
            "outputs": {},
            "errors": [],
        }

    async def plan(self, s):
        tasks = Planner(max_tasks=min(s.get("max_steps", self.max_steps), 4)).plan(
            min(s.get("max_steps", self.max_steps), 4), s["statement"]
        )
        return {"tasks": tasks, "task_status": {t["task_id"]: "pending" for t in tasks}}

    async def dispatch(self, s):
        completed = {task_id for task_id, status in s["task_status"].items() if status == "completed"}
        todo = Supervisor(s.get("max_steps", self.max_steps)).route(
            s["tasks"], completed, s["step_count"]
        )
        if not todo:
            return {"errors": list(s["errors"]) + ["no_runnable_tasks_or_step_budget_exhausted"]}

        async def one(t):
            inp = AgentInput(
                review_id=s["review_id"],
                tenant_id=s["tenant_id"],
                statement=s["statement"],
                policies=s["policies"],
                task_id=t["task_id"],
            )
            if self.deep_agent_executor is not None:
                output = await self.deep_agent_executor.run(t, inp)
            else:
                output = await self.agents[t["kind"]].run(inp)
            return t["task_id"], output

        results = await asyncio.gather(*(one(t) for t in todo), return_exceptions=True)
        outputs = dict(s["outputs"])
        status = dict(s["task_status"])
        errors = list(s["errors"])
        for t, r in zip(todo, results):
            if isinstance(r, Exception):
                status[t["task_id"]] = "failed"
                errors.append(f'{t["kind"]}:{type(r).__name__}')
            else:
                tid, out = r
                outputs[tid] = out.model_dump(mode="json")
                status[tid] = "completed"
        return {
            "outputs": outputs,
            "task_status": status,
            "errors": errors,
            "step_count": s["step_count"] + len(todo),
        }

    def after_dispatch(self, s):
        # Let the evaluator identify missing specialist outputs; a bounded rework
        # pass can then rerun the specialist set before terminal failure.
        return "evaluate"

    async def eval(self, s):
        findings = [f for o in s["outputs"].values() for f in o["findings"]]
        result = evaluate(
            s["outputs"], findings, s["policies"],
            expected_agents={task["kind"] for task in s["tasks"]},
        )
        return {"evaluation": result, "findings": findings}

    def after_eval(self, s):
        if s["evaluation"]["passed"]:
            return "guardrails"
        if s["rework"] < s.get("max_reworks", self.max_reworks):
            return "rework"
        return "failed"

    async def prepare_rework(self, s):
        # Re-run the bounded specialist set with fresh task outputs. The rework
        # counter is persisted in LangGraph state and cannot loop indefinitely.
        return {
            "rework": s.get("rework", 0) + 1,
            "outputs": {},
            "task_status": {t["task_id"]: "pending" for t in s["tasks"]},
            "errors": [],
            "step_count": 0,
        }

    async def guardrails(self, s):
        try:
            validate(s["findings"], s["policies"], s["tenant_id"])
            findings = sorted(
                s["findings"],
                key=lambda f: (f["category"], f["severity"], f["statement"]),
            )
            return {
                "guardrail_passed": True,
                "findings": findings,
                "final_result": {
                    "findings": findings,
                    "evaluation": s["evaluation"],
                    "policy_versions": sorted({p["version"] for p in s["policies"]}),
                },
                "status": "needs_human",
            }
        except Exception as exc:
            return {
                "guardrail_passed": False,
                "errors": s["errors"] + [f"guardrail:{type(exc).__name__}"],
            }

    def after_guardrails(self, s):
        return "human" if s.get("guardrail_passed") else "failed"

    async def human(self, s):
        decision = interrupt(
            {
                "kind": "compliance_review",
                "review_id": s["review_id"],
                "assessment": s.get("final_result"),
                "message": "Reviewer decision required",
            }
        )
        if not isinstance(decision, dict) or decision.get("decision") not in (
            "approve",
            "reject",
        ):
            raise ValueError("Invalid HITL resume payload")
        result = {**(s.get("final_result") or {}), "human_decision": decision}
        return {
            "human_decision": decision,
            "final_result": result,
            "status": "approved" if decision["decision"] == "approve" else "rejected",
        }

    async def failed(self, s):
        return {
            "status": "failed",
            "final_result": {
                "errors": s.get("errors", []),
                "evaluation": s.get("evaluation"),
            },
        }
