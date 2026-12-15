/**
 * Tests the harness server end to end against a fake HTTP Gateway, so no
 * model is called and nothing is billed. Each test starts its own server
 * process, because a server holds one session.
 *
 *   npm test
 */

import assert from "node:assert/strict";
import { type ChildProcess, spawn } from "node:child_process";
import { existsSync, mkdtempSync, readdirSync, readFileSync } from "node:fs";
import { createServer, type Server } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";

const PACKAGE_DIR = dirname(dirname(fileURLToPath(import.meta.url)));
const SERVER_TOKEN = "test-server-token";

// ---------------------------------------------------------------- fake gateway

type TurnReply = { status?: number; delayMs?: number; body: Record<string, unknown> };
interface FakeGateway {
	url: string;
	requests: { authorization: string | undefined; body: Record<string, unknown> }[];
	close: () => Promise<void>;
}

function turn(fields: { text?: string | null; tool_calls?: unknown[]; finish_reason: string; token: string }): Record<string, unknown> {
	return {
		text: fields.text ?? null,
		tool_calls: fields.tool_calls ?? [],
		finish_reason: fields.finish_reason,
		usage: {
			input_tokens: 100,
			output_tokens: 20,
			cached_input_tokens: 40,
			cache_write_5m_tokens: 0,
			cache_write_1h_tokens: 10,
			total_tokens: 120,
		},
		usd_cost: "0.001000",
		cache_hit: false,
		conversation_token: fields.token,
		engine: "claude",
		model: "claude-haiku-4-5",
		served_by_fallback: false,
	};
}

const WRITE_TURN = turn({
	finish_reason: "tool_use",
	tool_calls: [{ id: "toolu_1", name: "write", input: { path: "hello.txt", content: "hi there\n" } }],
	token: "tok-1",
});
const DONE_TURN = turn({ text: "Done.", finish_reason: "complete", token: "tok-2" });
const LS_TURN = turn({ finish_reason: "tool_use", tool_calls: [{ id: "toolu_ls", name: "ls", input: {} }], token: "tok-ls" });

async function startGateway(reply: (callNumber: number) => TurnReply): Promise<FakeGateway> {
	const requests: FakeGateway["requests"] = [];
	const server: Server = createServer(async (request, response) => {
		if (request.url === "/healthz") {
			response.writeHead(200, { "content-type": "application/json" });
			return response.end('{"status":"ok"}');
		}
		const chunks: Buffer[] = [];
		for await (const chunk of request) chunks.push(chunk as Buffer);
		requests.push({ authorization: request.headers.authorization, body: JSON.parse(Buffer.concat(chunks).toString("utf8")) });
		const r = reply(requests.length);
		if (r.delayMs) {
			// Ends early when the caller hangs up, so a pending delay never holds the test process open.
			await new Promise<void>((resolve) => {
				const timer = setTimeout(resolve, r.delayMs);
				response.once("close", () => {
					clearTimeout(timer);
					resolve();
				});
			});
		}
		if (response.destroyed) return;
		response.writeHead(r.status ?? 200, { "content-type": "application/json" });
		response.end(JSON.stringify(r.body));
	});
	await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
	const address = server.address() as { port: number };
	return {
		url: `http://127.0.0.1:${address.port}`,
		requests,
		close: () =>
			new Promise((resolve) => {
				server.closeAllConnections();
				server.close(() => resolve());
			}),
	};
}

// ---------------------------------------------------------------- harness server process

interface HarnessServer {
	url: string;
	workspace: string;
	process: ChildProcess;
	output: () => string;
	stop: () => Promise<void>;
}

const started: HarnessServer[] = [];
after(async () => {
	for (const server of started) await server.stop();
});

async function startServer(gatewayUrl: string, extraEnv: Record<string, string> = {}): Promise<HarnessServer> {
	const workspace = mkdtempSync(join(tmpdir(), "harness-test-workspace-"));
	const child = spawn(process.execPath, ["server/main.ts"], {
		cwd: PACKAGE_DIR,
		env: {
			PATH: process.env.PATH,
			HOME: process.env.HOME,
			HARNESS_SERVER_TOKEN: SERVER_TOKEN,
			PORT: "0",
			GATEWAY_URL: gatewayUrl,
			WORKSPACE_DIR: workspace,
			HEARTBEAT_SECONDS: "1",
			...extraEnv,
		},
		stdio: ["ignore", "pipe", "pipe"],
	});
	let output = "";
	child.stdout!.on("data", (chunk) => (output += chunk));
	child.stderr!.on("data", (chunk) => (output += chunk));
	const url = await new Promise<string>((resolve, reject) => {
		const timer = setTimeout(() => reject(new Error(`server did not start:\n${output}`)), 15_000);
		const check = () => {
			const match = output.match(/listening on (http:\/\/[\d.]+:\d+)/);
			if (match) {
				clearTimeout(timer);
				child.stdout!.off("data", check);
				resolve(match[1]!);
			}
		};
		child.stdout!.on("data", check);
		child.on("exit", (code) => reject(new Error(`server exited with ${code}:\n${output}`)));
	});
	const server: HarnessServer = {
		url,
		workspace,
		process: child,
		output: () => output,
		stop: async () => {
			if (child.exitCode === null && child.signalCode === null) {
				child.kill("SIGKILL");
				await new Promise((resolve) => child.once("exit", resolve));
			}
		},
	};
	started.push(server);
	return server;
}

async function api(
	server: HarnessServer,
	method: string,
	path: string,
	body?: unknown,
	token: string | null = SERVER_TOKEN,
): Promise<{ status: number; json: Record<string, unknown> }> {
	const headers: Record<string, string> = { "content-type": "application/json" };
	if (token) headers.authorization = `Bearer ${token}`;
	const response = await fetch(`${server.url}${path}`, {
		method,
		headers,
		body: body === undefined ? undefined : JSON.stringify(body),
	});
	return { status: response.status, json: (await response.json()) as Record<string, unknown> };
}

interface SseEvent {
	id: number;
	type: string;
	run_id: string;
	data: Record<string, unknown>;
}

/** Reads GET /events until `run_finished` for `runId`, starting after `lastEventId`. */
async function eventsUntilFinished(server: HarnessServer, runId: string, lastEventId = 0): Promise<SseEvent[]> {
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(), 20_000);
	const response = await fetch(`${server.url}/events`, {
		headers: { authorization: `Bearer ${SERVER_TOKEN}`, "last-event-id": String(lastEventId) },
		signal: controller.signal,
	});
	const decoder = new TextDecoder();
	const events: SseEvent[] = [];
	let buffer = "";
	try {
		for await (const chunk of response.body!) {
			buffer += decoder.decode(chunk as Uint8Array, { stream: true });
			let boundary: number;
			while ((boundary = buffer.indexOf("\n\n")) >= 0) {
				const frame = buffer.slice(0, boundary);
				buffer = buffer.slice(boundary + 2);
				const data = frame.split("\n").find((line) => line.startsWith("data: "));
				if (!data) continue;
				const event = JSON.parse(data.slice(6)) as SseEvent;
				events.push(event);
				if (event.type === "run_finished" && event.run_id === runId) return events;
			}
		}
	} finally {
		clearTimeout(timer);
		controller.abort();
	}
	throw new Error(`the event stream ended before run_finished for ${runId}`);
}

function runBody(overrides: Record<string, unknown> = {}): Record<string, unknown> {
	return {
		run_id: "task-1:0",
		harness_session_id: "task-1",
		prompt: "Create hello.txt containing a greeting.",
		acceptance_checks: ["test -f hello.txt"],
		profile: { name: "pi-lean", tools: ["read", "write", "edit", "ls"], max_turns: 10, max_minutes: 5 },
		grant_key: "rg_grant-key-1",
		max_output_tokens: 4096,
		...overrides,
	};
}

// ---------------------------------------------------------------- tests

test("with no token in its environment, the server takes one from the first POST /token and no other", async () => {
	// The worker starts the server with no token in its environment, where anything the agent runs could read
	// it, and sends it once the server is up, before any run exists.
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url, { HARNESS_SERVER_TOKEN: "" });
	const sent = "a".repeat(43);

	assert.equal((await api(server, "GET", "/health", undefined, sent)).status, 401, "nothing is authorized before it");
	assert.equal((await api(server, "POST", "/token", { token: "short" }, null)).status, 400);
	assert.equal((await api(server, "POST", "/token", { token: sent }, null)).status, 200);
	assert.equal((await api(server, "GET", "/health", undefined, sent)).status, 200);
	const second = await api(server, "POST", "/token", { token: "b".repeat(43) }, null);
	assert.equal(second.status, 409, "a second token is refused: whoever sent the first keeps the server");
	assert.equal((await api(server, "GET", "/health", undefined, "b".repeat(43))).status, 401);
	assert.equal((await api(server, "GET", "/health", undefined, sent)).status, 200);
	await server.stop();
	await gateway.close();
});

test("a server given its token in the environment, by a worker from before, refuses a POST /token", async () => {
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url);
	assert.equal((await api(server, "POST", "/token", { token: "c".repeat(43) }, null)).status, 409);
	assert.equal((await api(server, "GET", "/health")).status, 200);
	await server.stop();
	await gateway.close();
});

test("rejects a request without the server token", async () => {
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url);
	assert.equal((await api(server, "GET", "/health", undefined, null)).status, 401);
	assert.equal((await api(server, "GET", "/health", undefined, "wrong-token")).status, 401);
	const health = await api(server, "GET", "/health");
	assert.equal(health.status, 200);
	assert.equal((health.json.checks as Record<string, boolean>).gateway_reachable, true);
	await server.stop();
	await gateway.close();
});

test("runs a task, streams typed events, re-attaches by run_id, and continues the session in a follow-up", async () => {
	const gateway = await startGateway((n) => ({ body: n === 1 ? WRITE_TURN : DONE_TURN }));
	const server = await startServer(gateway.url);

	const run = await api(server, "POST", "/run", runBody());
	assert.equal(run.status, 202);
	assert.equal(run.json.run_id, "task-1:0");
	assert.equal(run.json.grant_key, undefined, "the grant key never appears in run state");

	const events = await eventsUntilFinished(server, "task-1:0");
	const types = events.map((e) => e.type);
	for (const type of ["turn_started", "model_call", "tool_call", "tool_result", "file_changed", "turn_finished", "run_finished"]) {
		assert.ok(types.includes(type), `missing ${type} in ${types.join(",")}`);
	}
	assert.deepEqual(
		events.map((e) => e.id),
		events.map((_, i) => i + 1),
		"event ids count up from 1",
	);
	assert.equal(events.find((e) => e.type === "file_changed")!.data.path, "hello.txt");
	// The model's words come as its call returns, ahead of the turn's end, and the turn says they were shown.
	const said = events.findIndex((e) => e.type === "model_text" && e.data.text === "Done.");
	const ended = events.findIndex((e, i) => i > said && e.type === "turn_finished");
	assert.ok(said >= 0 && ended > said, `model_text before turn_finished in ${types.join(",")}`);
	assert.equal(events[ended]!.data.text_shown, true);
	assert.equal(events.filter((e) => e.type === "turn_finished")[0]!.data.text_shown, false, "a turn with no words shows none");
	const finished = events.at(-1)!;
	assert.equal(finished.data.status, "FINISHED");
	assert.equal(finished.data.end_reason, "completed");
	assert.equal(readFileSync(join(server.workspace, "hello.txt"), "utf8"), "hi there\n");
	assert.deepEqual(readdirSync(server.workspace), ["hello.txt"], "pi's session file stays out of the workspace");

	// The model client sent the run's grant key, no engine or model, the session id as the cache key,
	// and the tool result in the HTTP Gateway's one shape for every engine.
	assert.equal(gateway.requests.length, 2);
	assert.equal(gateway.requests[0]!.authorization, "Bearer rg_grant-key-1");
	assert.ok(String(gateway.requests[0]!.body.system_prompt).includes("Before each tool call, write one short line"), "the agent is asked to say what it does next");
	assert.equal(gateway.requests[0]!.body.engine, undefined, "the grant decides the engine");
	assert.equal(gateway.requests[0]!.body.model, undefined, "the grant decides the model");
	assert.deepEqual(gateway.requests[0]!.body.prompt_cache, { retention: "extended", key: "task-1" });
	const secondMessages = gateway.requests[1]!.body.messages as Record<string, unknown>[];
	assert.deepEqual(secondMessages[1], { role: "assistant", content: "tok-1" });
	assert.equal(secondMessages[2]!.type, "tool_result");
	assert.equal(secondMessages[2]!.tool_call_id, "toolu_1");
	assert.equal(secondMessages[2]!.is_error, false);
	assert.equal(typeof (secondMessages[2]!.result as Record<string, unknown>).output, "string");
	assert.equal(secondMessages[2]!.role, undefined, "a neutral tool result has no role");

	const status = await api(server, "GET", "/status");
	assert.equal(status.json.status, "FINISHED");
	assert.equal(status.json.turns, 2);
	const usage = await api(server, "GET", "/usage?run_id=task-1:0");
	assert.deepEqual(
		{ ...usage.json },
		{
			run_id: "task-1:0",
			status: "FINISHED",
			input_tokens: 200,
			output_tokens: 40,
			cached_input_tokens: 80,
			cache_write_5m_tokens: 0,
			cache_write_1h_tokens: 20,
			calls: 2,
			failed_calls: 0,
			usd: 0.002,
		},
	);

	// The same run_id again re-attaches: no new pi run, no model call.
	const again = await api(server, "POST", "/run", runBody());
	assert.equal(again.status, 200);
	assert.equal(again.json.status, "FINISHED");
	assert.equal(gateway.requests.length, 2);

	// A different run_id cannot start a second session in this sandbox.
	assert.equal((await api(server, "POST", "/run", runBody({ run_id: "task-2:0", harness_session_id: "task-2" }))).status, 409);

	// Last-Event-ID resumes after the given event.
	const lastId = finished.id;
	const followup = await api(server, "POST", "/followup", {
		run_id: "task-1:followup-1",
		prompt: "Now say goodbye.",
		grant_key: "rg_grant-key-2",
	});
	assert.equal(followup.status, 202);
	assert.equal(followup.json.kind, "followup");
	assert.equal(followup.json.harness_session_id, "task-1");
	const followupEvents = await eventsUntilFinished(server, "task-1:followup-1", lastId);
	assert.equal(followupEvents[0]!.id, lastId + 1);
	assert.equal(followupEvents.at(-1)!.data.status, "FINISHED");
	assert.equal(gateway.requests.length, 3);
	assert.equal(gateway.requests[2]!.authorization, "Bearer rg_grant-key-2");
	const followupMessages = gateway.requests[2]!.body.messages as Record<string, unknown>[];
	assert.ok(followupMessages.length >= 5, "the follow-up sends the session's earlier turns");
	assert.deepEqual(followupMessages.at(-1), { role: "user", content: "Now say goodbye." });

	await server.stop();
	await gateway.close();
});

test("cancel stops pi during a model call and ends the run CANCELED", async () => {
	const gateway = await startGateway(() => ({ delayMs: 30_000, body: DONE_TURN }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody());
	while (gateway.requests.length === 0) await new Promise((resolve) => setTimeout(resolve, 50));

	const startedAt = Date.now();
	const canceled = await api(server, "POST", "/cancel");
	assert.equal(canceled.status, 200);
	assert.equal(canceled.json.status, "CANCELED");
	assert.ok(Date.now() - startedAt < 5_000, "cancel returns within seconds, not when the model call ends");
	const events = await eventsUntilFinished(server, "task-1:0");
	assert.equal(events.find((e) => e.type === "model_call")!.data.aborted, true);
	await server.stop();
	await gateway.close();
});

test("parallel tool calls sharing one id, as Gemini's do, each report their file and their result", async () => {
	const twoWrites = turn({
		finish_reason: "tool_use",
		tool_calls: [
			{ id: "write", name: "write", input: { path: "a.txt", content: "alpha" } },
			{ id: "write", name: "write", input: { path: "b.txt", content: "beta" } },
		],
		token: "tok-1",
	});
	const gateway = await startGateway((n) => ({ body: n === 1 ? twoWrites : DONE_TURN }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody());
	const events = await eventsUntilFinished(server, "task-1:0");

	const changed = events.filter((e) => e.type === "file_changed").map((e) => e.data.path);
	assert.deepEqual([...changed].sort(), ["a.txt", "b.txt"]);
	const results = (gateway.requests[1]!.body.messages as Record<string, unknown>[]).filter((m) => m.type === "tool_result");
	assert.deepEqual(
		results.map((m) => m.tool_call_id),
		["write", "write"],
		"both results go back, each in the neutral shape",
	);
	await server.stop();
	await gateway.close();
});

test("the turn limit ends the run with ERROR max_turns", async () => {
	const gateway = await startGateway(() => ({ body: LS_TURN }));
	const server = await startServer(gateway.url);
	const profile = { name: "pi-lean", tools: ["ls"], max_turns: 2, max_minutes: 5 };
	await api(server, "POST", "/run", runBody({ profile }));
	const events = await eventsUntilFinished(server, "task-1:0");
	const finished = events.at(-1)!;
	assert.equal(finished.data.status, "ERROR");
	assert.equal(finished.data.end_reason, "max_turns");
	assert.equal(gateway.requests.length, 2);
	// Every turn called a tool, so the run left no final words.
	const record = await api(server, "GET", "/record?run_id=task-1:0");
	assert.equal(record.status, 200);
	assert.equal(record.json.final_text, null);
	await server.stop();
	await gateway.close();
});

test("a failed gateway call ends the run with ERROR model_error", async () => {
	const gateway = await startGateway(() => ({ status: 500, body: { detail: "provider down" } }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody());
	const events = await eventsUntilFinished(server, "task-1:0");
	const finished = events.at(-1)!;
	assert.equal(finished.data.status, "ERROR");
	assert.equal(finished.data.end_reason, "model_error");
	assert.match(String(finished.data.error), /provider down/);
	assert.equal(gateway.requests.length, 1, "pi does not retry; the gateway's fallback chain is the only retry");
	const usage = await api(server, "GET", "/usage");
	assert.equal(usage.json.failed_calls, 1);
	await server.stop();
	await gateway.close();
});

test("a grant at its spend limit ends the run with ERROR spend_limit", async () => {
	const limit = {
		error: "run_grant_spend_limit",
		detail: "Run 'task-1:0' has spent $0.002 of its $0.001 limit, so no further turns are allowed on this grant.",
	};
	const gateway = await startGateway((n) => (n === 1 ? { body: LS_TURN } : { status: 402, body: limit }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody({ profile: { name: "pi-lean", tools: ["ls"], max_turns: 10, max_minutes: 5 } }));
	const events = await eventsUntilFinished(server, "task-1:0");
	const finished = events.at(-1)!;
	assert.equal(finished.data.status, "ERROR");
	assert.equal(finished.data.end_reason, "spend_limit");
	const refused = events.filter((e) => e.type === "model_call").at(-1)!;
	assert.equal(refused.data.error_code, "run_grant_spend_limit");
	assert.equal(gateway.requests.length, 2);
	await server.stop();
	await gateway.close();
});

test("submit_review records the verdict and ends the review run", async () => {
	const review = {
		verdict: "changes",
		summary: "The greeting file is missing its trailing newline.",
		findings: [{ path: "hello.txt", line: 1, body: "End the file with a newline." }],
		// The reviewer's judgment of the round before's findings, by the ids the prompt gave them.
		previous: [{ id: "1.1", fixed: true }, { id: " 1.2 ", fixed: false }],
	};
	// A finding marked as a follow-up does not block, so changes with only follow-ups is refused like changes with none.
	const empty = {
		verdict: "changes",
		summary: "Needs work.",
		findings: [{ path: "hello.txt", line: 1, body: "A comment would help.", blocking: false }],
	};
	const gateway = await startGateway((n) => ({
		body: turn({
			finish_reason: "tool_use",
			// The first call breaks the rule that changes needs a blocking finding, so the tool refuses it and pi tries again.
			tool_calls: [{ id: `toolu_review_${n}`, name: "submit_review", input: n === 1 ? empty : review }],
			token: `tok-review-${n}`,
		}),
	}));
	const server = await startServer(gateway.url);
	const profile = { name: "pi-review", tools: ["read", "ls", "submit_review"], max_turns: 10, max_minutes: 5 };
	await api(server, "POST", "/run", runBody({ profile }));
	const events = await eventsUntilFinished(server, "task-1:0");
	const finished = events.at(-1)!;
	assert.equal(finished.data.status, "FINISHED");
	// A finding with no mark blocks.
	const recorded = {
		...review,
		findings: review.findings.map((f) => ({ ...f, blocking: true })),
		previous: [{ id: "1.1", fixed: true }, { id: "1.2", fixed: false }],
	};
	assert.deepEqual(finished.data.review, recorded);
	const submitted = events.filter((e) => e.type === "review_submitted");
	assert.equal(submitted.length, 1);
	assert.equal(submitted[0]!.data.verdict, "changes");
	const refused = events.find((e) => e.type === "tool_result" && e.data.tool === "submit_review");
	assert.equal(refused?.data.is_error, true);
	// The accepted call ends the run: pi asks the gateway for no turn after it.
	assert.equal(gateway.requests.length, 2);
	const status = await api(server, "GET", "/status");
	assert.deepEqual(status.json.review, recorded);
	await server.stop();
	await gateway.close();
});

test("blocked ends the run with the outcome blocked, its what and its needs", async () => {
	const input = { what: "docker pull failed: the egress proxy refused registry-1.docker.io", needs: "registry-1.docker.io on the egress allowlist" };
	const gateway = await startGateway((n) => ({
		body: turn({ finish_reason: "tool_use", tool_calls: [{ id: `toolu_blocked_${n}`, name: "blocked", input }], token: `tok-blocked-${n}` }),
	}));
	const server = await startServer(gateway.url);
	const profile = { name: "pi-lean", tools: ["read", "write"], max_turns: 10, max_minutes: 5 };
	await api(server, "POST", "/run", runBody({ profile }));
	const events = await eventsUntilFinished(server, "task-1:0");
	const finished = events.at(-1)!;
	assert.equal(finished.data.status, "FINISHED");
	assert.equal(finished.data.end_reason, "blocked");
	assert.deepEqual(finished.data.blocked, input);
	assert.equal(finished.data.needs_work, null);
	assert.deepEqual(events.find((e) => e.type === "run_blocked")?.data, input);
	// The call ends the run: pi asks the gateway for no turn after it.
	assert.equal(gateway.requests.length, 1);
	const status = await api(server, "GET", "/status");
	assert.deepEqual(status.json.blocked, input);
	await server.stop();
	await gateway.close();
});

test("needs_work ends the run with the outcome needs_work and what is missing", async () => {
	const input = { what: "the useAction hook from the goals folder task, which has not merged" };
	const gateway = await startGateway((n) => ({
		body: turn({ finish_reason: "tool_use", tool_calls: [{ id: `toolu_needs_${n}`, name: "needs_work", input }], token: `tok-needs-${n}` }),
	}));
	const server = await startServer(gateway.url);
	const profile = { name: "pi-lean", tools: ["read", "write"], max_turns: 10, max_minutes: 5 };
	await api(server, "POST", "/run", runBody({ profile, needs_work: true }));
	const events = await eventsUntilFinished(server, "task-1:0");
	const finished = events.at(-1)!;
	assert.equal(finished.data.status, "FINISHED");
	assert.equal(finished.data.end_reason, "needs_work");
	assert.deepEqual(finished.data.needs_work, input);
	assert.equal(finished.data.blocked, null);
	assert.deepEqual(events.find((e) => e.type === "run_needs_work")?.data, input);
	const offered = (gateway.requests[0]!.body.tools as { name: string }[]).map((tool) => tool.name);
	assert.ok(offered.includes("needs_work") && offered.includes("blocked"), `needs_work and blocked are offered: ${offered.join(", ")}`);
	// The call ends the run: pi asks the gateway for no turn after it.
	assert.equal(gateway.requests.length, 1);
	const status = await api(server, "GET", "/status");
	assert.deepEqual(status.json.needs_work, input);
	await server.stop();
	await gateway.close();
});

test("needs_work is offered only when the run request says the control plane reads it", async () => {
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url);
	// The profile names it, but the request does not say the control plane reads its outcome.
	const profile = { name: "pi-lean", tools: ["read", "write", "needs_work"], max_turns: 5, max_minutes: 5 };
	await api(server, "POST", "/run", runBody({ profile }));
	const finished = (await eventsUntilFinished(server, "task-1:0")).at(-1)!;
	assert.equal(finished.data.end_reason, "completed");
	const offered = (gateway.requests[0]!.body.tools as { name: string }[]).map((tool) => tool.name);
	assert.equal(offered.includes("needs_work"), false, `needs_work is not offered: ${offered.join(", ")}`);
	assert.ok(offered.includes("blocked"), `blocked is offered: ${offered.join(", ")}`);
	await server.stop();
	await gateway.close();
});

test("the profile's bash allowlist refuses a program it does not name, and pi goes on", async () => {
	const gateway = await startGateway((n) =>
		n === 1
			? {
					body: turn({
						finish_reason: "tool_use",
						tool_calls: [{ id: "toolu_bash", name: "bash", input: { command: "ls && curl -s https://example.com" } }],
						token: "tok-bash",
					}),
				}
			: { body: DONE_TURN },
	);
	const server = await startServer(gateway.url, { HARNESS_ALLOW_BASH: "1" });
	const profile = { name: "pi-lean", tools: ["bash"], max_turns: 5, max_minutes: 5, bash_allow: ["ls", "git"] };
	await api(server, "POST", "/run", runBody({ profile, thinking: "high" }));
	const events = await eventsUntilFinished(server, "task-1:0");
	assert.equal(events.at(-1)!.data.status, "FINISHED");
	const result = events.find((e) => e.type === "tool_result" && e.data.tool === "bash");
	assert.equal(result?.data.is_error, true);
	assert.match(JSON.stringify(result?.data), /does not allow curl/);
	// The refusal went back to the model as the tool's result, and every turn carried the tier's thinking level.
	assert.equal(gateway.requests.length, 2);
	assert.match(JSON.stringify(gateway.requests[1]!.body.messages), /does not allow curl/);
	assert.deepEqual(
		gateway.requests.map((r) => r.body.thinking),
		["high", "high"],
	);
	await server.stop();
	await gateway.close();
});

test("a planning profile drafts issues with create_issue, which records them and writes nothing", async () => {
	const draft = (id: string, depends_on: string[]) => ({
		draft_id: id,
		repo: "owner/repo",
		title: `Build ${id}`,
		body: `Do ${id}.\n\n## Acceptance checks\n\n- make test`,
		depends_on,
	});
	const call = (id: string, input: Record<string, unknown>) =>
		turn({ finish_reason: "tool_use", tool_calls: [{ id: `toolu_${id}`, name: "create_issue", input }], token: `tok-${id}` });
	const gateway = await startGateway((n) =>
		n === 1
			? { body: call("a", draft("store", [])) }
			: n === 2
				? { body: call("b", { ...draft("api", ["store", "owner/repo#12"]), labels: ["backend", "backend"] }) }
				: n === 3
					? { body: call("c", draft("loop", ["loop"])) }
					: { body: DONE_TURN },
	);
	const server = await startServer(gateway.url);
	const profile = { name: "pi-plan", tools: ["read", "create_issue"], max_turns: 8, max_minutes: 5 };
	await api(server, "POST", "/run", runBody({ profile }));
	const events = await eventsUntilFinished(server, "task-1:0");

	assert.equal(events.at(-1)!.data.status, "FINISHED");
	const drafted = events.filter((e) => e.type === "issue_drafted").map((e) => e.data);
	assert.deepEqual(drafted, [
		{ ...draft("store", []), labels: [] },
		{ ...draft("api", ["store", "owner/repo#12"]), labels: ["backend"] },
	]);
	// A draft that depends on itself is refused, and the model is told.
	const results = events.filter((e) => e.type === "tool_result" && e.data.tool === "create_issue");
	assert.deepEqual(results.map((r) => r.data.is_error), [false, false, true]);
	assert.match(JSON.stringify(results[2]!.data), /cannot depend on itself/);
	// Nothing is written: the workspace is as empty as it started.
	assert.deepEqual(readdirSync(server.workspace), []);
	assert.equal(events.some((e) => e.type === "file_changed"), false);
	await server.stop();
	await gateway.close();
});

test("a planning profile decides on existing issues and summarizes its plan, with the tools create_issue brings", async () => {
	const call = (id: string, name: string, input: Record<string, unknown>) =>
		turn({ finish_reason: "tool_use", tool_calls: [{ id: `toolu_${id}`, name, input }], token: `tok-${id}` });
	const steps = [
		call("a", "plan_issue", { ref: "jira:VL-1", decision: "keep", reason: "Ready as it is.", depends_on: ["store", "store"] }),
		call("b", "plan_issue", { ref: "jira:VL-2", decision: "split", reason: "Two changes." }),
		call("c", "plan_issue", { ref: "jira:VL-2", decision: "split", reason: "Two changes.", replaced_by: ["store", "api"] }),
		call("d", "plan_issue", { ref: "jira:VL-3", decision: "leave_out", reason: "Done already." }),
		call("e", "plan_issue", { ref: "jira:VL-4", decision: "keep", reason: "x", depends_on: ["jira:VL-4"] }),
		call("f", "plan_summary", {
			summary: " Store first, then the API. ",
			gaps: ["No task covers export.", " ", "No task covers export.", "Scoring is capped at $1 a day."],
			choices: [
				// Trimmed, deduplicated and cut to four: these become buttons.
				{ gap: " Scoring is capped at $1 a day. ", options: ["$1 a day", " $5 a day ", "$5 a day", "No cap", "$10 a day", "$20 a day"] },
				// One answer is no choice, and an answer to a gap the summary lacks is dropped.
				{ gap: "No task covers export.", options: ["Leave it out"] },
				{ gap: "Not one of the gaps.", options: ["Yes", "No"] },
			],
			// Trimmed and deduplicated; a blank and a name that is not owner/name are dropped.
			needs_repos: ["acme/billing", " acme/billing ", " ", "billing", "acme/billing/api"],
		}),
	];
	const gateway = await startGateway((n) => ({ body: steps[n - 1] ?? DONE_TURN }));
	const server = await startServer(gateway.url);
	// The profile names create_issue alone: a deploy never rewrites a deployment's stored profiles.
	const profile = { name: "pi-plan", tools: ["read", "create_issue"], max_turns: 10, max_minutes: 5 };
	await api(server, "POST", "/run", runBody({ profile }));
	const events = await eventsUntilFinished(server, "task-1:0");

	assert.equal(events.at(-1)!.data.status, "FINISHED");
	const offered = (gateway.requests[0]!.body.tools as { name: string }[]).map((tool) => tool.name);
	assert.equal(["create_issue", "plan_issue", "plan_summary"].every((name) => offered.includes(name)), true);
	assert.deepEqual(
		events.filter((e) => e.type === "issue_planned").map((e) => e.data),
		[
			{ ref: "jira:VL-1", decision: "keep", reason: "Ready as it is.", depends_on: ["store"], replaced_by: [] },
			{ ref: "jira:VL-2", decision: "split", reason: "Two changes.", depends_on: [], replaced_by: ["store", "api"] },
			{ ref: "jira:VL-3", decision: "leave_out", reason: "Done already.", depends_on: [], replaced_by: [] },
		],
	);
	// A split with no replacement, and an issue that waits on itself, are refused, and the model is told how to go on.
	const results = events.filter((e) => e.type === "tool_result" && e.data.tool === "plan_issue");
	assert.deepEqual(results.map((r) => r.data.is_error), [false, true, false, false, true]);
	assert.match(JSON.stringify(results[1]!.data), /names the drafts that replace jira:VL-2 in replaced_by/);
	assert.match(JSON.stringify(results[4]!.data), /cannot depend on itself/);
	assert.deepEqual(events.filter((e) => e.type === "plan_summarized").map((e) => e.data), [
		{
			summary: "Store first, then the API.",
			gaps: ["No task covers export.", "Scoring is capped at $1 a day."],
			choices: [{ gap: "Scoring is capped at $1 a day.", options: ["$1 a day", "$5 a day", "No cap", "$10 a day"] }],
			needs_repos: ["acme/billing"],
		},
	]);
	assert.deepEqual(readdirSync(server.workspace), []);
	await server.stop();
	await gateway.close();
});

test("create_issue is offered only to a profile that names it", async () => {
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody({ profile: { name: "pi-lean", tools: ["read"], max_turns: 5, max_minutes: 5 } }));
	await eventsUntilFinished(server, "task-1:0");
	const offered = (gateway.requests[0]!.body.tools as { name: string }[]).map((tool) => tool.name);
	assert.equal(["create_issue", "plan_issue", "plan_summary"].some((name) => offered.includes(name)), false);
	await server.stop();
	await gateway.close();
});

test("pi's bash tool runs with no NODE_ENV, so a repo's npm ci installs its devDependencies", async () => {
	const gateway = await startGateway((n) =>
		n === 1
			? {
					body: turn({
						finish_reason: "tool_use",
						tool_calls: [{ id: "toolu_env", name: "bash", input: { command: 'echo "NODE_ENV=[${NODE_ENV:-}]"' } }],
						token: "tok-env",
					}),
				}
			: { body: DONE_TURN },
	);
	const server = await startServer(gateway.url, { HARNESS_ALLOW_BASH: "1", NODE_ENV: "production" });
	const profile = { name: "pi-lean", tools: ["bash"], max_turns: 5, max_minutes: 5 };
	await api(server, "POST", "/run", runBody({ profile }));
	const events = await eventsUntilFinished(server, "task-1:0");
	const result = events.find((e) => e.type === "tool_result" && e.data.tool === "bash");
	assert.equal(result?.data.is_error, false);
	assert.match(JSON.stringify(result?.data), /NODE_ENV=\[\]/);
	await server.stop();
	await gateway.close();
});

test("a run with no thinking level sends none, so the gateway's default applies", async () => {
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody());
	await eventsUntilFinished(server, "task-1:0");
	assert.equal("thinking" in gateway.requests[0]!.body, false);
	await server.stop();
	await gateway.close();
});

test("rejects bad run requests", async () => {
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url);
	const bash = { name: "pi-lean", tools: ["read", "bash"], max_turns: 10, max_minutes: 5 };
	assert.equal((await api(server, "POST", "/run", runBody({ profile: bash }))).status, 400);
	assert.equal((await api(server, "POST", "/run", runBody({ prompt: "" }))).status, 400);
	assert.equal((await api(server, "POST", "/run", runBody({ harness_session_id: "../escape" }))).status, 400);
	assert.equal((await api(server, "POST", "/run", runBody({ grant_key: undefined }))).status, 400);
	assert.equal((await api(server, "POST", "/run", runBody({ thinking: "extreme" }))).status, 400);
	assert.equal((await api(server, "POST", "/run", runBody({ needs_work: "yes" }))).status, 400);
	const noLimit = await api(server, "POST", "/run", runBody({ max_output_tokens: undefined }));
	assert.equal(noLimit.status, 400);
	assert.match(JSON.stringify(noLimit.json), /max_output_tokens/);
	const emptyAllow = { name: "pi-lean", tools: ["read"], max_turns: 10, max_minutes: 5, bash_allow: [] };
	assert.equal((await api(server, "POST", "/run", runBody({ profile: emptyAllow }))).status, 400);
	assert.equal((await api(server, "GET", "/status")).status, 404);
	assert.equal(gateway.requests.length, 0);
	await server.stop();
	await gateway.close();
});

test("SIGTERM during a run stops pi and exits within seconds", async () => {
	const gateway = await startGateway(() => ({ delayMs: 30_000, body: DONE_TURN }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody());
	while (gateway.requests.length === 0) await new Promise((resolve) => setTimeout(resolve, 50));
	const startedAt = Date.now();
	server.process.kill("SIGTERM");
	const code = await new Promise((resolve) => server.process.once("exit", resolve));
	assert.equal(code, 0);
	assert.ok(Date.now() - startedAt < 5_000, `exit took ${Date.now() - startedAt} ms`);
	assert.match(server.output(), /ERROR \(server_shutdown\)/);
	assert.ok(existsSync(server.workspace));
	await gateway.close();
});

test("update_plan comes with write and records the plan as a plan_updated event", async () => {
	const steps = [
		{ step: "Read the code", status: "done" },
		{ step: "Fix the bug", status: "in_progress" },
	];
	const gateway = await startGateway((n) => ({
		body:
			n === 1
				? turn({ finish_reason: "tool_use", tool_calls: [{ id: "toolu_plan", name: "update_plan", input: { steps } }], token: "tok-plan" })
				: turn({ text: "Done.", finish_reason: "complete", token: "tok-done" }),
	}));
	const server = await startServer(gateway.url);
	const profile = { name: "pi-lean", tools: ["read", "write", "edit"], max_turns: 10, max_minutes: 5 };
	await api(server, "POST", "/run", runBody({ profile }));
	const events = await eventsUntilFinished(server, "task-1:0");
	const plans = events.filter((e) => e.type === "plan_updated");
	assert.equal(plans.length, 1);
	assert.deepEqual(plans[0]!.data.steps, steps);
	const offered = (gateway.requests[0]!.body.tools as { name: string }[]).map((t) => t.name);
	assert.ok(offered.includes("update_plan"), `update_plan is offered: ${offered.join(", ")}`);
	await server.stop();
	await gateway.close();
});

test("GET /record returns the run's final words, plan, files and how each acceptance check ended", async () => {
	const steps = [{ step: "Write the file", status: "done" }];
	const call = (id: string, name: string, input: Record<string, unknown>) =>
		turn({ finish_reason: "tool_use", tool_calls: [{ id: `toolu_${id}`, name, input }], token: `tok-${id}` });
	const replies = [
		call("plan", "update_plan", { steps }),
		WRITE_TURN,
		call("check1", "bash", { command: "test -f missing.txt" }),
		call("check2", "bash", { command: "cd  WORKSPACE &&  test -f hello.txt" }),
		call("other", "bash", { command: "false" }),
		turn({ text: "  Wrote hello.txt, and test -f hello.txt passes.  ", finish_reason: "complete", token: "tok-done" }),
	];
	let workspace = "";
	const gateway = await startGateway((n) => ({
		body: JSON.parse(JSON.stringify(replies[n - 1] ?? DONE_TURN).replace("WORKSPACE", workspace)),
	}));
	const server = await startServer(gateway.url, { HARNESS_ALLOW_BASH: "1" });
	workspace = server.workspace;
	const profile = { name: "pi-lean", tools: ["read", "write", "bash"], max_turns: 10, max_minutes: 5 };
	const checks = ["test -f hello.txt", "test -f missing.txt", "make lint"];
	assert.equal((await api(server, "GET", "/record")).status, 404, "no run, no record");
	await api(server, "POST", "/run", runBody({ profile, acceptance_checks: checks }));
	await eventsUntilFinished(server, "task-1:0");

	const record = await api(server, "GET", "/record?run_id=task-1:0");
	assert.equal(record.status, 200);
	assert.deepEqual(record.json, {
		run_id: "task-1:0",
		status: "FINISHED",
		final_text: "Wrote hello.txt, and test -f hello.txt passes.",
		plan: steps,
		files_changed: ["hello.txt"],
		checks: [
			{ check: "test -f hello.txt", ran: true, passed: true },
			{ check: "test -f missing.txt", ran: true, passed: false },
			{ check: "make lint", ran: false, passed: null },
		],
		commands: { run: 3, failed: 2 },
	});
	assert.equal((await api(server, "GET", "/record?run_id=nope")).status, 404);
	await server.stop();
	await gateway.close();
});

test("a message or a stop with no run in progress is refused", async () => {
	const gateway = await startGateway(() => ({ body: turn({ text: "Done.", finish_reason: "complete", token: "tok" }) }));
	const server = await startServer(gateway.url);
	const message = await api(server, "POST", "/messages", { text: "Use the helper.", when: "next_turn" });
	assert.equal(message.status, 409);
	const stop = await api(server, "POST", "/stop", {});
	assert.equal(stop.status, 409);
	await server.stop();
	await gateway.close();
});

const TIDY_SKILL = {
	name: "tidy-notes",
	files: {
		"SKILL.md": "---\nname: tidy-notes\ndescription: Tidy a file of notes, one idea per line.\n---\n\nRead the notes, then tidy them.\n",
		"scripts/tidy.py": "print('tidy')\n",
	},
};

test("a run loads the skills it is sent, and tells the model of them", async () => {
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url);

	const run = await api(server, "POST", "/run", runBody({ skills: [TIDY_SKILL] }));
	assert.equal(run.status, 202);
	await eventsUntilFinished(server, "task-1:0");

	const sent = JSON.stringify(gateway.requests[0]!.body);
	assert.ok(sent.includes("tidy-notes"), "the model is told the skill's name");
	assert.ok(sent.includes("Tidy a file of notes, one idea per line."), "and what it is for");
	assert.ok(sent.includes("run-skills"), "and where to read it: the server's own directory, not the repo");
	assert.ok(!sent.includes("Read the notes, then tidy them."), "its instructions are read when it is used, not sent up front");
	await server.stop();
	await gateway.close();
});

test("a run sent no skills loads none", async () => {
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody());
	await eventsUntilFinished(server, "task-1:0");
	assert.ok(!JSON.stringify(gateway.requests[0]!.body).includes("run-skills"));
	await server.stop();
	await gateway.close();
});

test("a run sent the repository's guidance has it in its system prompt, after the server's own instructions", async () => {
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url);
	const guidance = "--- the repository's guidance: AGENTS.md ---\nRun `make check` before finishing.\n--- end of the repository's guidance ---";
	await api(server, "POST", "/run", runBody({ guidance }));
	await eventsUntilFinished(server, "task-1:0");
	const sent = JSON.stringify(gateway.requests[0]!.body);
	assert.ok(sent.includes("Run `make check` before finishing."), "the guidance goes to the model");
	assert.ok(sent.indexOf("Before each tool call") < sent.indexOf("make check"), "after the server's own instructions");
	await server.stop();
	await gateway.close();
});

test("a run sent no guidance has none, and guidance that is not text is refused", async () => {
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url);
	const refused = await api(server, "POST", "/run", runBody({ guidance: 7 }));
	assert.equal(refused.status, 400);
	await api(server, "POST", "/run", runBody());
	await eventsUntilFinished(server, "task-1:0");
	assert.ok(!JSON.stringify(gateway.requests[0]!.body).includes("the repository's guidance"));
	await server.stop();
	await gateway.close();
});

test("a skill whose file would leave its directory, or that has no SKILL.md, is refused", async () => {
	const gateway = await startGateway(() => ({ body: DONE_TURN }));
	const server = await startServer(gateway.url);
	const escaping = { name: "tidy-notes", files: { "SKILL.md": "x", "../../etc/passwd": "x" } };
	const refused = await api(server, "POST", "/run", runBody({ skills: [escaping] }));
	assert.equal(refused.status, 400);
	assert.match(String(refused.json.error), /leaves the skill's directory/);
	const empty = await api(server, "POST", "/run", runBody({ skills: [{ name: "tidy-notes", files: { "notes.md": "x" } }] }));
	assert.equal(empty.status, 400);
	const misnamed = await api(server, "POST", "/run", runBody({ skills: [{ name: "../up", files: { "SKILL.md": "x" } }] }));
	assert.equal(misnamed.status, 400);
	assert.equal(gateway.requests.length, 0, "no run started");
	await server.stop();
	await gateway.close();
});

const CUT_OFF_TURN = turn({
	text: "I will write the whole file",
	finish_reason: "length",
	tool_calls: [{ id: "toolu_cut", name: "write", input: { path: "partial.txt", content: "half" } }],
	token: "tok-cut",
});

test("a reply cut off at the output limit is not the end: the model is told, and the run goes on", async () => {
	const gateway = await startGateway((n) => ({ body: n === 1 ? CUT_OFF_TURN : n === 2 ? WRITE_TURN : DONE_TURN }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody());
	const events = await eventsUntilFinished(server, "task-1:0");
	const finished = events.at(-1)!;
	assert.equal(finished.data.status, "FINISHED");
	assert.equal(finished.data.end_reason, "completed");
	assert.equal(gateway.requests.length, 3);
	const next = JSON.stringify(gateway.requests[1]!.body.messages);
	assert.match(next, /cut off at the output limit/);
	assert.match(next, /one edit or one file per tool call/);
	assert.equal(existsSync(join(server.workspace, "partial.txt")), false, "a cut-off tool call is never applied");
	assert.equal(existsSync(join(server.workspace, "hello.txt")), true);
	const cut = events.filter((e) => e.type === "reply_cut_off");
	assert.equal(cut.length, 1);
	assert.equal(cut[0]!.data.in_a_row, 1);
	await server.stop();
	await gateway.close();
});

test("three cut-off replies in a row end the run with ERROR cut_off", async () => {
	const gateway = await startGateway(() => ({ body: CUT_OFF_TURN }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody());
	const events = await eventsUntilFinished(server, "task-1:0");
	const finished = events.at(-1)!;
	assert.equal(finished.data.status, "ERROR");
	assert.equal(finished.data.end_reason, "cut_off");
	assert.match(String(finished.data.error), /output limit/);
	assert.equal(gateway.requests.length, 3);
	assert.equal(events.filter((e) => e.type === "reply_cut_off").length, 3);
	await server.stop();
	await gateway.close();
});

test("a reply that is not cut off resets the count", async () => {
	const replies = [CUT_OFF_TURN, CUT_OFF_TURN, LS_TURN, CUT_OFF_TURN, CUT_OFF_TURN, DONE_TURN];
	const gateway = await startGateway((n) => ({ body: replies[n - 1]! }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody());
	const events = await eventsUntilFinished(server, "task-1:0");
	assert.equal(events.at(-1)!.data.end_reason, "completed");
	assert.equal(gateway.requests.length, 6);
	await server.stop();
	await gateway.close();
});

test("the output limit sent to the model is the run's max_output_tokens", async () => {
	const gateway = await startGateway((n) => ({ body: n === 1 ? WRITE_TURN : DONE_TURN }));
	const server = await startServer(gateway.url);
	await api(server, "POST", "/run", runBody({ max_output_tokens: 12345 }));
	await eventsUntilFinished(server, "task-1:0");
	assert.deepEqual(
		gateway.requests.map((r) => r.body.max_response_tokens),
		[12345, 12345],
	);
	await server.stop();
	await gateway.close();
});
