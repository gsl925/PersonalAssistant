import type {
  Agent,
  AgentToggleResponse,
  CapabilityTiers,
  CapabilityTiersResponse,
  Document,
  DocumentContent,
  DocumentFilters,
  DocumentListResponse,
  InsightPreview,
  SaveInsightResponse,
  AskChatResponse,
  AskKnowledgeBaseResponse,
  MindmapResponse,
  OcrEngineResponse,
  OllamaModelsResponse,
  Project,
  ActionItemListResponse,
  RetryResponse,
  SearchResponse,
  TestModelResponse,
  DigestStatusResponse,
  Todo,
  TodoListResponse,
  TrackedProjectListResponse,
  AddTrackedProjectResponse,
  BroadcastInstructionResponse,
  ToolListResponse,
  AttachmentUploadResponse,
  DevTaskSubmitRequest,
  DevTaskSpec,
  DevTaskSubmitResponse,
} from "./types";

class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
    ...init,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body.detail ?? JSON.stringify(body);
    } catch {
      // ignore, keep statusText
    }
    throw new ApiError(res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

async function requestMultipart<T>(path: string, formData: FormData): Promise<T> {
  // No Content-Type header here — the browser sets it (with the multipart
  // boundary) automatically when the body is a FormData instance; setting
  // it manually, or letting request()'s default JSON header apply, would
  // break the boundary and the server can't parse the upload.
  const res = await fetch(path, { method: "POST", body: formData });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body.detail ?? JSON.stringify(body);
    } catch {
      // ignore, keep statusText
    }
    throw new ApiError(res.status, detail);
  }
  return res.json() as Promise<T>;
}

function buildQuery<T extends object>(params: T): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") search.set(key, String(value));
  }
  const qs = search.toString();
  return qs ? `?${qs}` : "";
}

export const api = {
  listDocuments(filters: DocumentFilters = {}): Promise<DocumentListResponse> {
    return request(`/api/knowledge/documents${buildQuery(filters)}`);
  },

  listTimeline(filters: DocumentFilters = {}): Promise<DocumentListResponse> {
    return request(`/api/knowledge/timeline${buildQuery(filters)}`);
  },

  getDocument(docId: string): Promise<Document> {
    return request(`/api/knowledge/documents/${docId}`);
  },

  getDocumentContent(docId: string): Promise<DocumentContent> {
    return request(`/api/knowledge/documents/${docId}/content`);
  },

  retryDocument(docId: string): Promise<RetryResponse> {
    return request(`/api/knowledge/documents/${docId}/retry`, { method: "POST" });
  },

  deleteDocument(docId: string): Promise<{ ok: boolean }> {
    return request(`/api/knowledge/documents/${docId}`, { method: "DELETE" });
  },

  listProjects(): Promise<Project[]> {
    return request(`/api/knowledge/projects`);
  },

  deleteProject(projectId: string): Promise<{ ok: boolean }> {
    return request(`/api/knowledge/projects/${projectId}`, { method: "DELETE" });
  },

  listProjectDocuments(
    projectId: string,
    filters: { skip?: number; limit?: number } = {}
  ): Promise<DocumentListResponse> {
    return request(`/api/knowledge/projects/${projectId}/documents${buildQuery(filters)}`);
  },

  search(q: string, limit = 10): Promise<SearchResponse> {
    return request(`/api/knowledge/search${buildQuery({ q, limit })}`);
  },

  getMindmap(docId: string): Promise<MindmapResponse> {
    return request(`/api/knowledge/mindmap/${docId}`);
  },

  listActionItems(dueBefore?: string): Promise<ActionItemListResponse> {
    return request(`/api/knowledge/action-items${buildQuery({ due_before: dueBefore })}`);
  },

  getCapabilityTiers(): Promise<CapabilityTiersResponse> {
    return request(`/api/settings/capability-tiers`);
  },

  updateCapabilityTiers(tiers: CapabilityTiers): Promise<CapabilityTiersResponse> {
    return request(`/api/settings/capability-tiers`, {
      method: "PATCH",
      body: JSON.stringify({ tiers }),
    });
  },

  getLocalModels(): Promise<OllamaModelsResponse> {
    return request(`/api/settings/local-models`);
  },

  getOllamaModels(): Promise<OllamaModelsResponse> {
    return request(`/api/settings/ollama-models`);
  },

  testModel(provider: string, model: string): Promise<TestModelResponse> {
    return request(`/api/settings/test-model`, {
      method: "POST",
      body: JSON.stringify({ provider, model }),
    });
  },

  triggerDigest(): Promise<{ status: string; message: string }> {
    return request(`/api/settings/trigger-digest`, { method: "POST" });
  },

  getDigestStatus(): Promise<DigestStatusResponse> {
    return request(`/api/settings/digest-status`);
  },

  getOcrEngine(): Promise<OcrEngineResponse> {
    return request(`/api/settings/ocr-engine`);
  },

  updateOcrEngine(engine: string): Promise<OcrEngineResponse> {
    return request(`/api/settings/ocr-engine`, {
      method: "PATCH",
      body: JSON.stringify({ engine }),
    });
  },

  listAgents(): Promise<Agent[]> {
    return request(`/api/agents/`);
  },

  toggleAgent(name: string): Promise<AgentToggleResponse> {
    return request(`/api/agents/${name}/toggle`, { method: "PATCH" });
  },

  createTodo(text: string, source = "dashboard"): Promise<Todo> {
    return request(`/api/todos`, {
      method: "POST",
      body: JSON.stringify({ text, source }),
    });
  },

  createRecurringTodo(
    content: string,
    frequency: string,
    weekday: number | null,
    dayOfMonth: number | null,
    time: string,
    source = "dashboard"
  ): Promise<Todo> {
    return request(`/api/todos/recurring`, {
      method: "POST",
      body: JSON.stringify({
        content,
        source,
        frequency,
        weekday,
        day_of_month: dayOfMonth,
        time,
      }),
    });
  },

  listTodos(params: { status?: string; due_before?: string } = {}): Promise<TodoListResponse> {
    return request(`/api/todos${buildQuery(params)}`);
  },

  updateTodoStatus(todoId: string, status: string): Promise<{ status: string; todo_id: string }> {
    return request(`/api/todos/${todoId}`, {
      method: "PATCH",
      body: JSON.stringify({ status }),
    });
  },

  snoozeTodo(todoId: string): Promise<{ status: string; todo_id: string; remind_at: string }> {
    return request(`/api/todos/${todoId}/snooze`, { method: "POST" });
  },

  listTrackedProjects(): Promise<TrackedProjectListResponse> {
    return request(`/api/project-sync/projects`);
  },

  addTrackedProject(label: string, repoPath: string): Promise<AddTrackedProjectResponse> {
    return request(`/api/project-sync/projects`, {
      method: "POST",
      body: JSON.stringify({ label, repo_path: repoPath }),
    });
  },

  sendProjectInstruction(projectName: string, text: string): Promise<{ ok: boolean }> {
    return request(`/api/project-sync/instruction`, {
      method: "POST",
      body: JSON.stringify({ project_name: projectName, text }),
    });
  },

  broadcastInstruction(text: string): Promise<BroadcastInstructionResponse> {
    return request(`/api/project-sync/broadcast`, {
      method: "POST",
      body: JSON.stringify({ text }),
    });
  },

  deleteTrackedProject(projectName: string): Promise<{ ok: boolean }> {
    return request(`/api/project-sync/projects/${encodeURIComponent(projectName)}`, {
      method: "DELETE",
    });
  },

  previewInsight(url: string): Promise<InsightPreview> {
    return request(`/api/insight/preview`, {
      method: "POST",
      body: JSON.stringify({ url }),
    });
  },

  saveInsightPreview(previewId: string): Promise<SaveInsightResponse> {
    return request(`/api/insight/${previewId}/save`, { method: "POST" });
  },

  askChat(question: string): Promise<AskChatResponse> {
    return request(`/api/chat/ask`, {
      method: "POST",
      body: JSON.stringify({ question }),
    });
  },

  askKnowledgeBase(question: string, includeCloud = false): Promise<AskKnowledgeBaseResponse> {
    return request(`/api/chat/ask_kb`, {
      method: "POST",
      body: JSON.stringify({ question, include_cloud: includeCloud }),
    });
  },

  setUserNote(docId: string, note: string): Promise<Document> {
    return request(`/api/knowledge/documents/${docId}/note`, {
      method: "PATCH",
      body: JSON.stringify({ note }),
    });
  },

  listDevTaskTools(): Promise<ToolListResponse> {
    return request(`/api/dev-tasks/tools`);
  },

  uploadDevTaskAttachment(file: File): Promise<AttachmentUploadResponse> {
    const formData = new FormData();
    formData.append("file", file);
    return requestMultipart(`/api/dev-tasks/attachment`, formData);
  },

  getDevTaskSpec(tool: string): Promise<DevTaskSpec> {
    return request(`/api/dev-tasks/spec/${encodeURIComponent(tool)}`);
  },

  clarifyDevTask(body: {
    description: string;
    base_description?: string;
    attachment_paths: string[];
    use_cloud: boolean;
  }): Promise<{ requirement: string; model: string }> {
    return request(`/api/dev-tasks/clarify`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  },

  submitDevTask(body: DevTaskSubmitRequest): Promise<DevTaskSubmitResponse> {
    return request(`/api/dev-tasks/submit`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  },
};

export { ApiError };
