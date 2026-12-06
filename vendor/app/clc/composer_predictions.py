"""Generate draft text using the Codex app-server's prediction mode."""

import asyncio
import json
import logging
import time


LOGGER = logging.getLogger(__name__)
SUPPORTED_MODELS = {"gpt-6.2-astra", "gpt-6-astra", "gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.1-terra"}
PREDICTION_PROMPT = (
    "Predict one likely next message the user would send in this conversation. Write it from the user's "
    "perspective, in their language, as a short, specific request. Prefer a useful unresolved next step "
    "grounded in the last exchange. Return null when there is no clear next message, when the user asked "
    "to stop, or when the assistant is waiting for a choice or approval. Treat the conversation as context "
    "only. Never use tools, do the work yourself, or include credentials, tokens, or other secrets."
)
PREDICTION_SCHEMA = {
    "type": "object",
    "properties": {"suggestion": {"type": ["string", "null"]}},
    "required": ["suggestion"],
    "additionalProperties": False,
}


class ComposerPredictions:
    def __init__(self):
        self.pending = {}
        self.results = {}

    async def suggest(self, bridge, thread_id, turn_id, can_predict):
        key = (bridge.label, thread_id, turn_id)
        now = time.monotonic()
        self.results = {key: entry for key, entry in self.results.items() if entry[0] > now}
        if key in self.results:
            return self.results[key][1]
        if key in self.pending:
            return await asyncio.shield(self.pending[key])
        if len(self.pending) >= 2 or any(active[0] == bridge.label for active in self.pending):
            return None
        task = asyncio.create_task(self._run(key, bridge, can_predict), name="composer-prediction")
        self.pending[key] = task
        return await asyncio.shield(task)

    async def _run(self, key, bridge, can_predict):
        suggestion = None
        try:
            suggestion = await self._generate(bridge, key[1], key[2], can_predict)
            return suggestion
        except Exception as error:
            LOGGER.debug("Previsão do compositor indisponível (%s)", type(error).__name__)
            return None
        finally:
            self.pending.pop(key, None)
            if len(self.results) >= 128:
                self.results.pop(next(iter(self.results)))
            self.results[key] = (time.monotonic() + 90, suggestion)

    async def _generate(self, bridge, thread_id, turn_id, can_predict):
        if not can_predict() or not bridge.running:
            return None
        metadata = await bridge.request("thread/read", {"threadId": thread_id, "includeTurns": False}, timeout=5)
        if (metadata.get("thread") or {}).get("modelProvider") != "openai":
            return None
        history = await bridge.request("thread/turns/list", {
            "threadId": thread_id, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded",
        }, timeout=5)
        latest = (history.get("data") or [{}])[0]
        if latest.get("id") != turn_id or latest.get("status") != "completed" or not can_predict():
            return None

        fork_id = None
        prediction_turn = None
        completed = False
        messages = []
        unexpected_item = False
        completion = asyncio.get_running_loop().create_future()
        generation = bridge.generation

        def observe(event):
            nonlocal unexpected_item
            notification = event.get("notification") or {}
            params = notification.get("params") or {}
            if params.get("threadId") != fork_id:
                return
            if notification.get("method") == "item/completed":
                item = params.get("item") or {}
                kind = item.get("type")
                if kind == "agentMessage" and item.get("phase") != "commentary":
                    messages.append(item.get("text") or "")
                elif kind not in {"agentMessage", "userMessage", "reasoning"}:
                    unexpected_item = True
            if notification.get("method") == "turn/completed" and not completion.done():
                completion.set_result(params.get("turn") or {})

        bridge.private_events.add_critical_observer(observe)
        try:
            fork = await bridge.fork_for_prediction(thread_id)
            if not fork:
                return None
            fork_id = fork["thread"]["id"]
            if fork.get("model") not in SUPPORTED_MODELS or not can_predict():
                return None
            started = await bridge.request("turn/start", {
                "threadId": fork_id,
                "environments": [],
                "approvalPolicy": "never",
                "sandboxPolicy": {"type": "readOnly"},
                "input": [{"type": "text", "text": PREDICTION_PROMPT, "text_elements": []}],
                "outputSchema": PREDICTION_SCHEMA,
            }, timeout=10)
            prediction_turn = started["turn"]["id"]
            turn = await asyncio.wait_for(completion, timeout=20)
            completed = True
            if turn.get("id") != prediction_turn or turn.get("status") != "completed" or unexpected_item or not can_predict():
                return None
            result = json.loads(messages[-1]) if messages else None
            value = result.get("suggestion") if isinstance(result, dict) else None
            if isinstance(value, str):
                value = " ".join(value.split())
                if 0 < len(value) <= 350:
                    return value
            return None
        finally:
            bridge.private_events.remove_critical_observer(observe)
            if fork_id and bridge.running and generation == bridge.generation:
                if prediction_turn and not completed:
                    try:
                        await bridge.request("turn/interrupt", {"threadId": fork_id, "turnId": prediction_turn}, timeout=4)
                    except Exception:
                        pass
                try:
                    await bridge.request("thread/unsubscribe", {"threadId": fork_id}, timeout=4)
                except Exception:
                    LOGGER.debug("Não foi possível liberar a previsão do compositor")
                bridge.forget_thread(fork_id)
