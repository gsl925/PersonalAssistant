import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { api } from "../api/client";
import type { AcceptanceCase, DevTaskSpec, DevTaskSubmitRequest, OllamaModel, ToolOut } from "../api/types";

const TASK_TYPE_OPTIONS = ["彙整報表", "log 解析計算數值", "修改既有工具", "建立自動化腳本", "其他"];

const INPUT_SOURCE_OPTIONS = [
  "單一指定檔案",
  "整個資料夾（可能多層）",
  "執行一個指令產生（例如跑測試程式抓 stdout）",
  "讀取別的程式已產出的 log/result",
];
const FILE_FILTER_OPTIONS = ["依副檔名", "依檔名關鍵字/pattern", "依檔案內容關鍵字", "不篩選，全都要"];
const FOLDER_DEPTH_OPTIONS = ["層級固定已知", "層級不固定"];

const EXTRACTION_METHOD_OPTIONS = ["固定欄位/行號", "關鍵字定位", "正規表達式", "講不清楚，用範例示範"];
const CALC_METHOD_OPTIONS = ["原始值直接複製，不計算", "需要換算（加總/平均/單位轉換…）", "需要比對門檻判斷 PASS/FAIL"];
const EXCEPTION_HANDLING_OPTIONS = [
  "格式不一致時容錯跳過，不中斷",
  "格式不一致時中斷並回報",
  "缺資料時用預設值/留空",
  "缺資料時視為失敗",
];
const COMPARISON_SCOPE_OPTIONS = ["單一檔案/單筆分析", "跨多個檔案比較（例如多個 SN 疊圖比較趨勢）", "跨多次執行比較（同一個 SN 的歷史趨勢）"];

const OUTPUT_FORMAT_OPTIONS = [
  "CSV",
  "Excel",
  "JSON",
  "純文字報告",
  "圖表（折線圖/圖片）",
  "執行檔本體（.bat/.cmd/.exe）",
  "原始腳本（不打包）",
];
const COMPLETION_REPORT_OPTIONS = ["獨立 result 檔案", "process exit code / errorlevel"];
const RESULT_FORMAT_OPTIONS = ["JSON", "CSV", "TXT"];

function CheckboxGroup({
  label,
  options,
  selected,
  onChange,
}: {
  label: string;
  options: string[];
  selected: string[];
  onChange: (next: string[]) => void;
}) {
  function toggle(opt: string) {
    onChange(selected.includes(opt) ? selected.filter((o) => o !== opt) : [...selected, opt]);
  }
  return (
    <div style={{ marginBottom: 10 }}>
      <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>{label}</label>
      <div style={{ display: "flex", flexWrap: "wrap", gap: "6px 14px" }}>
        {options.map((opt) => (
          <label key={opt} style={{ fontSize: 12, display: "flex", alignItems: "center", gap: 4 }}>
            <input type="checkbox" checked={selected.includes(opt)} onChange={() => toggle(opt)} />
            {opt}
          </label>
        ))}
      </div>
    </div>
  );
}

const blankCase = (expect_fail = false): AcceptanceCase => ({
  args: "",
  stdin: "",
  expected: "",
  match: "exact",
  expect_fail,
});

const initialCases = (): AcceptanceCase[] => [blankCase(false), blankCase(true)];

// Mirrors backend/tasks/acceptance.validate_cases so the user is told before submitting.
function casesProblem(cases: AcceptanceCase[]): string | null {
  const filled = cases.filter((c) => c.args.trim() || c.expected.trim() || (c.stdin ?? "").trim() || c.expect_fail);
  if (!filled.some((c) => !c.expect_fail && c.expected.trim())) {
    return "至少要有 1 筆「成功」案例：填入參數與預期輸出（例如 參數 C3FC0100 → 預期輸出 00130243）";
  }
  if (!filled.some((c) => c.expect_fail)) {
    return "至少要有 1 筆「預期失敗」案例：勾選「預期失敗」，並填一個錯誤的輸入（例如 ZZ），工具必須報錯";
  }
  const bad = filled.findIndex((c) => /[&|<>^%]/.test(c.args));
  if (bad >= 0) return `第 ${bad + 1} 筆的參數含有不允許的字元（& | < > ^ %）`;
  return null;
}

function SectionCard({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="card" style={{ marginBottom: 14 }}>
      <div style={{ fontWeight: 600, fontSize: 14, marginBottom: 8 }}>{title}</div>
      {children}
    </div>
  );
}

export default function DevTaskView() {
  const [tools, setTools] = useState<ToolOut[]>([]);
  const [ollamaModels, setOllamaModels] = useState<OllamaModel[]>([]);
  const [localModel, setLocalModel] = useState("");
  const [description, setDescription] = useState("");
  const [referencePath, setReferencePath] = useState("");
  const [targetTool, setTargetTool] = useState("");
  const [newToolName, setNewToolName] = useState("");
  const [notify, setNotify] = useState<"default" | "none">("default");

  // Several attachments are allowed; each is already uploaded (path = repo-relative).
  const [attachments, setAttachments] = useState<{ name: string; path: string }[]>([]);
  const [uploading, setUploading] = useState(false);
  const [dragOver, setDragOver] = useState(false);

  const [taskType, setTaskType] = useState("");
  const [exampleInput, setExampleInput] = useState("");
  const [exampleOutput, setExampleOutput] = useState("");

  const [inputSource, setInputSource] = useState<string[]>([]);
  const [fileFilter, setFileFilter] = useState<string[]>([]);
  const [filterDetail, setFilterDetail] = useState("");
  const [folderDepth, setFolderDepth] = useState("");

  const [extractionMethod, setExtractionMethod] = useState<string[]>([]);
  const [calcMethod, setCalcMethod] = useState<string[]>([]);
  const [exceptionHandling, setExceptionHandling] = useState<string[]>([]);
  const [comparisonScope, setComparisonScope] = useState<string[]>([]);

  const [outputFormat, setOutputFormat] = useState<string[]>([]);
  const [completionReport, setCompletionReport] = useState<string[]>([]);
  const [resultFormat, setResultFormat] = useState("");
  const [keepFullLog, setKeepFullLog] = useState(true);
  const [baseDescription, setBaseDescription] = useState("");
  const [testCases, setTestCases] = useState<AcceptanceCase[]>(initialCases);
  const [casesWaived, setCasesWaived] = useState(false);
  const [waivedReason, setWaivedReason] = useState("");
  const importRef = useRef<HTMLInputElement>(null);
  const [deliveryFormat, setDeliveryFormat] = useState<"exe_bat" | "powershell_bat" | "bat_only">("exe_bat");
  const [needsGui, setNeedsGui] = useState(false);
  const [inputModes, setInputModes] = useState<Array<"prompt" | "config">>([]);

  const [additionalNotes, setAdditionalNotes] = useState("");

  const [submitting, setSubmitting] = useState(false);
  const [resultMsg, setResultMsg] = useState("");

  // Requirement clarification: a vision-capable model rewrites the rough request +
  // screenshots into a clear requirement; the user must confirm it before submitting.
  const [clarified, setClarified] = useState("");
  const [clarifiedBy, setClarifiedBy] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [useCloud, setUseCloud] = useState(false);
  const [clarifying, setClarifying] = useState(false);

  // Inputs changed after clarifying -> the confirmed text may be stale, ask again.
  useEffect(() => {
    setConfirmed(false);
  }, [description, baseDescription, attachments, useCloud]);

  async function clarify() {
    setClarifying(true);
    setResultMsg("");
    try {
      const res = await api.clarifyDevTask({
        description,
        base_description: baseDescription.trim() || undefined,
        attachment_paths: attachments.map((a) => a.path),
        use_cloud: useCloud,
      });
      setClarified(res.requirement);
      setClarifiedBy(res.model);
      setConfirmed(false);
    } catch (err) {
      setResultMsg(err instanceof Error ? `✗ 釐清失敗：${err.message}` : "✗ 釐清失敗");
    } finally {
      setClarifying(false);
    }
  }

  function submitBlockReason(): string | null {
    if (!clarified.trim()) return "請先按「讓 AI 釐清需求」，確認它理解的內容";
    if (!confirmed) return "請檢查上面釐清後的需求，確認無誤後勾選「我確認」";
    return casesBlockReason();
  }

  useEffect(() => {
    api.listDevTaskTools().then((res) => setTools(res.items)).catch(() => setTools([]));
    api.getOllamaModels().then((res) => setOllamaModels(res.models)).catch(() => setOllamaModels([]));
  }, []);

  async function uploadFile(file: File) {
    setUploading(true);
    setResultMsg("");
    try {
      const res = await api.uploadDevTaskAttachment(file);
      setAttachments((prev) => [...prev, { name: file.name, path: res.relative_path }]);
    } catch (err) {
      setResultMsg(err instanceof Error ? `✗ 附件上傳失敗：${err.message}` : "✗ 附件上傳失敗");
    } finally {
      setUploading(false);
    }
  }

  async function uploadFiles(files: FileList | File[]) {
    for (const f of Array.from(files)) await uploadFile(f);
  }

  function clearAttachment() {
    setAttachments([]);
  }

  async function submit() {
    // The confirmed, clarified requirement is the whole requirement (it already folds in the existing one).
    const trimmed = clarified.trim();
    const problem = submitBlockReason();
    if (problem) {
      setResultMsg(`✗ ${problem}`);
      return;
    }
    setSubmitting(true);
    setResultMsg("");
    try {
      await api.submitDevTask(buildRequest(trimmed));
      setResultMsg("✓ 已送出，寫入 factory-tools 的「📮 你的指示」，下次開互動 session 或巡邏時會處理。");
      setDescription("");
      setBaseDescription("");
      setClarified("");
      setConfirmed(false);
      setTestCases(initialCases());
      setCasesWaived(false);
      setWaivedReason("");
      setReferencePath("");
      setTargetTool("");
      setNewToolName("");
      setNotify("default");
      setTaskType("");
      setExampleInput("");
      setExampleOutput("");
      setInputSource([]);
      setFileFilter([]);
      setFilterDetail("");
      setFolderDepth("");
      setExtractionMethod([]);
      setCalcMethod([]);
      setExceptionHandling([]);
      setComparisonScope([]);
      setOutputFormat([]);
      setCompletionReport([]);
      setResultFormat("");
      setKeepFullLog(true);
      setAdditionalNotes("");
      clearAttachment();
    } catch (err) {
      setResultMsg(err instanceof Error ? `✗ ${err.message}` : "✗ 發生錯誤");
    } finally {
      setSubmitting(false);
    }
  }

  function casesBlockReason(): string | null {
    if (casesWaived) return waivedReason.trim() ? null : "勾了「免驗收」就要寫理由";
    return casesProblem(testCases);
  }

  function buildRequest(trimmed: string): DevTaskSubmitRequest {
    return {
        description: trimmed,
        // The clarified requirement already includes the existing one.
        base_description: undefined,
        test_cases: casesWaived ? [] : testCases.filter((c) => c.args.trim() || c.expected.trim() || (c.stdin ?? "").trim() || c.expect_fail).map((c) => ({ ...c, stdin: c.stdin?.trim() ? c.stdin : undefined })),
        cases_waived_reason: casesWaived ? waivedReason.trim() : undefined,
        reference_path: referencePath.trim() || undefined,
        attachment_paths: attachments.length ? attachments.map((a) => a.path) : undefined,
        target_tool: targetTool || undefined,
        new_tool_name: newToolName.trim() || undefined,
        notify,
        task_type: taskType || undefined,
        example_input: exampleInput.trim() || undefined,
        example_output: exampleOutput.trim() || undefined,
        input_source: inputSource.length ? inputSource : undefined,
        file_filter: fileFilter.length ? fileFilter : undefined,
        filter_detail: filterDetail.trim() || undefined,
        folder_depth: folderDepth || undefined,
        extraction_method: extractionMethod.length ? extractionMethod : undefined,
        calc_method: calcMethod.length ? calcMethod : undefined,
        exception_handling: exceptionHandling.length ? exceptionHandling : undefined,
        comparison_scope: comparisonScope.length ? comparisonScope : undefined,
        output_format: outputFormat.length ? outputFormat : undefined,
        completion_report: completionReport.length ? completionReport : undefined,
        result_format: resultFormat || undefined,
        keep_full_log: keepFullLog,
        additional_notes: additionalNotes.trim() || undefined,
        local_model: localModel || undefined,
        delivery_format: deliveryFormat,
        needs_gui: deliveryFormat === "exe_bat" && needsGui,
        input_modes: deliveryFormat === "exe_bat" ? inputModes : [],
    };
  }

  // Fill the form from a saved/imported spec. The spec's description becomes the
  // read-only "existing requirements" block; the main box is left for what is NEW.
  function applySpec(spec: DevTaskSpec) {
    setBaseDescription(spec.description ?? "");
    setDescription("");
    setReferencePath(spec.reference_path ?? "");
    const paths = [...(spec.attachment_path ? [spec.attachment_path] : []), ...(spec.attachment_paths ?? [])];
    setAttachments(paths.map((p) => ({ name: p.split("/").pop() ?? p, path: p })));
    setTaskType(spec.task_type ?? "");
    setExampleInput(spec.example_input ?? "");
    setExampleOutput(spec.example_output ?? "");
    setInputSource(spec.input_source ?? []);
    setFileFilter(spec.file_filter ?? []);
    setFilterDetail(spec.filter_detail ?? "");
    setFolderDepth(spec.folder_depth ?? "");
    setExtractionMethod(spec.extraction_method ?? []);
    setCalcMethod(spec.calc_method ?? []);
    setExceptionHandling(spec.exception_handling ?? []);
    setComparisonScope(spec.comparison_scope ?? []);
    setOutputFormat(spec.output_format ?? []);
    setCompletionReport(spec.completion_report ?? []);
    setResultFormat(spec.result_format ?? "");
    setKeepFullLog(spec.keep_full_log ?? true);
    setAdditionalNotes(spec.additional_notes ?? "");
    setDeliveryFormat(spec.delivery_format ?? "exe_bat");
    setNeedsGui(!!spec.needs_gui);
    setInputModes(spec.input_modes ?? []);
    const cases = (spec.test_cases ?? []).map((c) => ({ ...blankCase(), ...c, stdin: c.stdin ?? "" }));
    setTestCases(cases.length ? cases : initialCases());
    setCasesWaived(!!spec.cases_waived_reason);
    setWaivedReason(spec.cases_waived_reason ?? "");
  }

  async function loadSavedSpec() {
    if (!targetTool) return;
    setResultMsg("");
    try {
      applySpec(await api.getDevTaskSpec(targetTool));
      setResultMsg(`✓ 已載入「${targetTool}」上次的需求與驗收案例。上面只需要填這次新增／修改的部分。`);
    } catch (err) {
      setResultMsg(err instanceof Error ? `✗ ${err.message}` : "✗ 載入失敗");
    }
  }

  async function importSpecFile(file: File) {
    try {
      const spec = JSON.parse(await file.text()) as DevTaskSpec;
      applySpec(spec);
      setResultMsg(`✓ 已匯入「${file.name}」。上面只需要填這次新增／修改的部分。`);
    } catch {
      setResultMsg("✗ 匯入失敗：不是有效的需求檔（.json）");
    }
  }

  function exportSpecFile() {
    const req = buildRequest(description.trim());
    const spec: DevTaskSpec = {
      version: 1,
      ...req,
      description: clarified.trim()
        ? clarified.trim()
        : baseDescription.trim()
          ? `${baseDescription.trim()}\n\n【追加】${description.trim()}`.trim()
          : description.trim(),
      base_description: undefined,
    };
    const blob = new Blob([JSON.stringify(spec, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${targetTool || newToolName.trim() || "task"}_需求.json`;
    a.click();
    URL.revokeObjectURL(url);
  }

  return (
    <div>
      <p className="muted" style={{ fontSize: 12 }}>
        這裡只是「開場」——送出後會寫進 factory-tools 的 📮 你的指示，實際開發還是要開互動 session 或等巡邏處理，不是即時聊天室。下面的選項沒勾就代表不需要，盡量用選的，講不清楚才用文字欄位。
      </p>

      <SectionCard title="🛠️ 新開發任務">
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center", marginBottom: 6 }}>
          <button onClick={loadSavedSpec} disabled={!targetTool} title="先在下面選「目標工具」">
            📥 載入所選工具上次的需求
          </button>
          <button onClick={() => importRef.current?.click()}>📂 匯入需求檔 (.json)</button>
          <button onClick={exportSpecFile}>💾 匯出目前表單</button>
          <input
            ref={importRef}
            type="file"
            accept=".json,application/json"
            style={{ display: "none" }}
            onChange={(e) => {
              const file = e.target.files?.[0];
              if (file) importSpecFile(file);
              e.target.value = "";
            }}
          />
        </div>
        <p className="muted" style={{ fontSize: 11, marginTop: 0, marginBottom: 10 }}>
          改既有工具時，先在下面選「目標工具」再按載入；原本的需求與驗收案例會沿用（舊案例自動變成回歸測試），你只填新增的部分。
        </p>
        {baseDescription && (
          <div style={{ marginBottom: 10 }}>
            <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>
              既有需求（沿用，可直接修改）{" "}
              <button onClick={() => setBaseDescription("")} style={{ marginLeft: 6 }}>
                清除
              </button>
            </label>
            <textarea
              rows={5}
              value={baseDescription}
              onChange={(e) => setBaseDescription(e.target.value)}
              style={{ width: "100%", resize: "vertical" }}
            />
          </div>
        )}
        <div style={{ marginBottom: 10 }}>
          <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>
            {baseDescription ? "這次新增／修改的需求" : "需求描述"}
          </label>
          <textarea
            rows={4}
            placeholder="描述想要的功能或改動…"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            style={{ width: "100%", resize: "vertical" }}
          />
        </div>

        <div style={{ marginBottom: 10 }}>
          <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>任務類型（選填，只影響提示文字）</label>
          <select value={taskType} onChange={(e) => setTaskType(e.target.value)} style={{ width: "100%" }}>
            <option value="">— 未指定 —</option>
            {TASK_TYPE_OPTIONS.map((t) => (
              <option key={t} value={t}>
                {t}
              </option>
            ))}
          </select>
        </div>

        <div style={{ marginBottom: 10 }}>
          <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>參考路徑（選填）</label>
          <input
            type="text"
            placeholder="例如既有範例程式碼或資料的路徑"
            value={referencePath}
            onChange={(e) => setReferencePath(e.target.value)}
            style={{ width: "100%" }}
          />
        </div>

        <div style={{ marginBottom: 10 }}>
          <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>附件（選填）</label>
          <div
            onDragOver={(e) => {
              e.preventDefault();
              setDragOver(true);
            }}
            onDragLeave={() => setDragOver(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragOver(false);
              if (e.dataTransfer.files?.length) uploadFiles(e.dataTransfer.files);
            }}
            style={{
              border: `1px dashed ${dragOver ? "var(--accent, #4a9eff)" : "var(--border, #444)"}`,
              borderRadius: 6,
              padding: 14,
              textAlign: "center",
              fontSize: 12,
            }}
          >
            {attachments.map((a) => (
              <div key={a.path} style={{ marginBottom: 4 }}>
                📎 {a.name}
                <button
                  style={{ marginLeft: 8 }}
                  onClick={() => setAttachments(attachments.filter((x) => x.path !== a.path))}
                >
                  移除
                </button>
              </div>
            ))}
            {uploading && <div>上傳中…</div>}
            <label style={{ cursor: "pointer" }}>
              {attachments.length ? "再加更多檔案：" : "拖曳檔案到這裡，或"}
              <input
                type="file"
                multiple
                style={{ display: "none" }}
                onChange={(e) => {
                  if (e.target.files?.length) uploadFiles(e.target.files);
                  e.target.value = "";
                }}
              />
              <span style={{ textDecoration: "underline", marginLeft: 4 }}>點此選擇檔案</span>
            </label>
          </div>
        </div>

        <div style={{ marginBottom: 14, padding: 10, border: "1px solid var(--border, #444)", borderRadius: 6 }}>
          <div style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap" }}>
            <button onClick={clarify} disabled={clarifying || uploading || (!description.trim() && !baseDescription.trim() && !attachments.length)}>
              {clarifying ? "釐清中…（本機模型可能要一兩分鐘）" : "🔍 讓 AI 釐清需求"}
            </button>
            <label style={{ fontSize: 12 }}>
              <input type="checkbox" checked={useCloud} onChange={(e) => setUseCloud(e.target.checked)} />{" "}
              使用雲端 Claude（較準，但截圖會送到外部）
            </label>
          </div>
          <p className="muted" style={{ fontSize: 11, margin: "6px 0 0" }}>
            預設用本機模型讀圖，圖片不會離開這台電腦。送出前一定要先釐清並確認。
          </p>
          {clarified && (
            <div style={{ marginTop: 10 }}>
              <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>
                AI 理解的需求（{clarifiedBy}）— 請檢查、可直接修改，送出的就是這一份
              </label>
              <textarea
                rows={12}
                value={clarified}
                onChange={(e) => {
                  setClarified(e.target.value);
                  setConfirmed(false);
                }}
                style={{ width: "100%", resize: "vertical" }}
              />
              <label style={{ fontSize: 12, display: "block", marginTop: 6 }}>
                <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />{" "}
                我確認這份需求正確（【待確認】的項目我已補充或不需要）
              </label>
            </div>
          )}
        </div>

        <div className="filter-bar" style={{ marginBottom: 10 }}>
          <div style={{ flex: 1 }}>
            <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>目標工具</label>
            <select
              value={targetTool}
              onChange={(e) => setTargetTool(e.target.value)}
              style={{ width: "100%" }}
            >
              <option value="">— 未指定，交給分類判斷 —</option>
              {tools.map((t) => (
                <option key={t.name} value={t.name}>
                  {t.display_name}
                </option>
              ))}
            </select>
          </div>
          <div style={{ flex: 1 }}>
            <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>
              或新工具名稱（未選現有工具時）
            </label>
            <input
              type="text"
              placeholder="例如：log_checker_b"
              value={newToolName}
              onChange={(e) => setNewToolName(e.target.value)}
              disabled={!!targetTool}
              style={{ width: "100%" }}
            />
          </div>
        </div>

        <div style={{ marginBottom: 0 }}>
          <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>
            本次使用的 local 模型（測效能用，留空 = 預設 qwen3-coder:30b）
          </label>
          <select value={localModel} onChange={(e) => setLocalModel(e.target.value)} style={{ width: "100%" }}>
            <option value="">— 預設 —</option>
            {ollamaModels.map((m) => (
              <option key={m.name} value={m.name}>
                {m.name}
              </option>
            ))}
          </select>
        </div>
      </SectionCard>

      <SectionCard title="📎 範例配對（最強的溝通方式——講不清楚的邏輯，示範一次比描述準確）">
        <div style={{ marginBottom: 10 }}>
          <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>範例輸入 / 現況</label>
          <textarea
            rows={3}
            placeholder="貼一段真實 log 文字，或彙整類的一列真實原始資料…"
            value={exampleInput}
            onChange={(e) => setExampleInput(e.target.value)}
            style={{ width: "100%", resize: "vertical" }}
          />
        </div>
        <div style={{ marginBottom: 0 }}>
          <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>範例輸出 / 期望結果</label>
          <textarea
            rows={3}
            placeholder="這段輸入應該被解析/彙整出的具體數值或格式…"
            value={exampleOutput}
            onChange={(e) => setExampleOutput(e.target.value)}
            style={{ width: "100%", resize: "vertical" }}
          />
        </div>
      </SectionCard>

      <SectionCard title="📥 INPUT">
        <CheckboxGroup label="來源型態" options={INPUT_SOURCE_OPTIONS} selected={inputSource} onChange={setInputSource} />
        <CheckboxGroup label="檔案篩選" options={FILE_FILTER_OPTIONS} selected={fileFilter} onChange={setFileFilter} />
        {fileFilter.some((f) => f !== "不篩選，全都要") && fileFilter.length > 0 && (
          <div style={{ marginBottom: 10 }}>
            <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>篩選細節（副檔名/關鍵字內容）</label>
            <input
              type="text"
              placeholder="例如：.csv，或關鍵字「Result」"
              value={filterDetail}
              onChange={(e) => setFilterDetail(e.target.value)}
              style={{ width: "100%" }}
            />
          </div>
        )}
        <div style={{ marginBottom: 0 }}>
          <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>資料夾層級</label>
          <select value={folderDepth} onChange={(e) => setFolderDepth(e.target.value)} style={{ width: "100%" }}>
            <option value="">— 未指定 —</option>
            {FOLDER_DEPTH_OPTIONS.map((o) => (
              <option key={o} value={o}>
                {o}
              </option>
            ))}
          </select>
        </div>
      </SectionCard>

      <SectionCard title="🧩 邏輯">
        <CheckboxGroup
          label="抓取方式"
          options={EXTRACTION_METHOD_OPTIONS}
          selected={extractionMethod}
          onChange={setExtractionMethod}
        />
        <CheckboxGroup label="判斷/計算" options={CALC_METHOD_OPTIONS} selected={calcMethod} onChange={setCalcMethod} />
        <CheckboxGroup
          label="例外狀況處理"
          options={EXCEPTION_HANDLING_OPTIONS}
          selected={exceptionHandling}
          onChange={setExceptionHandling}
        />
        <CheckboxGroup
          label="比較範圍（沒勾 = 各自獨立分析，不用比較）"
          options={COMPARISON_SCOPE_OPTIONS}
          selected={comparisonScope}
          onChange={setComparisonScope}
        />
      </SectionCard>

      <SectionCard title="🧪 驗收案例（必填：系統會用這些案例實際跑成品，全部通過才算完成）">
        <p className="muted" style={{ fontSize: 11, marginTop: 0 }}>
          至少 1 筆「成功」（參數 → 預期輸出）和 1 筆「預期失敗」（錯誤輸入，工具必須報錯並以非 0 結束）。參數不能含 &amp; | &lt; &gt; ^ %。
          「雙擊詢問」的工具，參數留空、在 stdin 填要輸入的值，比對選「包含」。
        </p>
        {!casesWaived && casesProblem(testCases) && (
          <p style={{ fontSize: 12, color: "#e5a50a", margin: "4px 0 8px" }}>⚠️ {casesProblem(testCases)}</p>
        )}
        {!casesWaived && (
          <div style={{ overflowX: "auto" }}>
            <table style={{ width: "100%", fontSize: 12, borderCollapse: "collapse" }}>
              <thead>
                <tr style={{ textAlign: "left" }}>
                  <th>參數</th>
                  <th>stdin（選填）</th>
                  <th>預期輸出</th>
                  <th>比對</th>
                  <th>預期失敗</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {testCases.map((c, i) => {
                  const set = (patch: Partial<AcceptanceCase>) =>
                    setTestCases(testCases.map((x, j) => (j === i ? { ...x, ...patch } : x)));
                  return (
                    <tr key={i}>
                      <td><input type="text" value={c.args} onChange={(e) => set({ args: e.target.value })} placeholder="例如 C3FC0100" style={{ width: "100%" }} /></td>
                      <td><input type="text" value={c.stdin ?? ""} onChange={(e) => set({ stdin: e.target.value })} style={{ width: "100%" }} /></td>
                      <td><input type="text" value={c.expected} onChange={(e) => set({ expected: e.target.value })} placeholder={c.expect_fail ? "（選填）錯誤訊息要包含的字" : "例如 00130243"} style={{ width: "100%" }} /></td>
                      <td>
                        <select value={c.match} onChange={(e) => set({ match: e.target.value as "exact" | "contains" })}>
                          <option value="exact">完全相同</option>
                          <option value="contains">包含</option>
                        </select>
                      </td>
                      <td style={{ textAlign: "center" }}><input type="checkbox" checked={c.expect_fail} onChange={(e) => set({ expect_fail: e.target.checked })} /></td>
                      <td><button onClick={() => setTestCases(testCases.filter((_, j) => j !== i))} disabled={testCases.length <= 1}>✕</button></td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            <button style={{ marginTop: 6 }} onClick={() => setTestCases([...testCases, blankCase()])}>＋ 新增一列</button>
          </div>
        )}
        <label style={{ fontSize: 12, display: "flex", alignItems: "center", gap: 4, marginTop: 8 }}>
          <input type="checkbox" checked={casesWaived} onChange={(e) => setCasesWaived(e.target.checked)} />
          這個任務無法用輸出比對（例如只產生檔案），免驗收——報告會明確標示「未驗收」
        </label>
        {casesWaived && (
          <input
            type="text"
            placeholder="免驗收的理由（必填）"
            value={waivedReason}
            onChange={(e) => setWaivedReason(e.target.value)}
            style={{ width: "100%", marginTop: 4 }}
          />
        )}
      </SectionCard>

      <SectionCard title="📤 OUTPUT">
        <div style={{ marginBottom: 10 }}>
          <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>
            交付形式（產線電腦沒有 Python，成品要整個資料夾複製過去就能跑）
          </label>
          <select
            value={deliveryFormat}
            onChange={(e) => setDeliveryFormat(e.target.value as "exe_bat" | "powershell_bat" | "bat_only")}
            style={{ width: "100%" }}
          >
            <option value="exe_bat">exe + bat（預設：邏輯在 exe，現場只改 bat 的設定區）</option>
            <option value="powershell_bat">PowerShell + bat（簡單任務；現場可直接改 .ps1）</option>
            <option value="bat_only">只有 bat（極簡單、不涉及大數運算）</option>
          </select>
          {deliveryFormat === "exe_bat" && (
            <>
              <div className="muted" style={{ fontSize: 12, marginTop: 6 }}>
                輸入方式：命令列參數與拖放到 bat 一定支援；不勾選下面兩項時，由 agent 依任務判斷。
              </div>
              {([
                ["prompt", "雙擊 bat 沒帶參數時，詢問輸入（適合手動輸入單一值）"],
                ["config", "現場可調的值放 settings.ini（與 bat 同資料夾）"],
              ] as const).map(([key, text]) => (
                <label key={key} style={{ fontSize: 12, display: "flex", alignItems: "center", gap: 4, marginTop: 4 }}>
                  <input
                    type="checkbox"
                    checked={inputModes.includes(key)}
                    onChange={(e) =>
                      setInputModes(e.target.checked ? [...inputModes, key] : inputModes.filter((m) => m !== key))
                    }
                  />
                  {text}
                </label>
              ))}
            </>
          )}
          {deliveryFormat === "exe_bat" && (
            <label style={{ fontSize: 12, display: "flex", alignItems: "center", gap: 4, marginTop: 6 }}>
              <input type="checkbox" checked={needsGui} onChange={(e) => setNeedsGui(e.target.checked)} />
              需要圖形介面（預設不勾，產線工具純命令列）
            </label>
          )}
        </div>
        <CheckboxGroup label="交付格式" options={OUTPUT_FORMAT_OPTIONS} selected={outputFormat} onChange={setOutputFormat} />
        <CheckboxGroup
          label="完成狀態回報"
          options={COMPLETION_REPORT_OPTIONS}
          selected={completionReport}
          onChange={setCompletionReport}
        />
        {completionReport.includes("獨立 result 檔案") && (
          <div style={{ marginBottom: 10 }}>
            <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>result 檔案格式</label>
            <select value={resultFormat} onChange={(e) => setResultFormat(e.target.value)} style={{ width: "100%" }}>
              <option value="">— 未指定 —</option>
              {RESULT_FORMAT_OPTIONS.map((o) => (
                <option key={o} value={o}>
                  {o}
                </option>
              ))}
            </select>
          </div>
        )}
        <label style={{ fontSize: 12, display: "flex", alignItems: "center", gap: 4, marginBottom: 0 }}>
          <input type="checkbox" checked={keepFullLog} onChange={(e) => setKeepFullLog(e.target.checked)} />
          保留完整執行過程 log（預設開啟——出問題時要能直接貼給人看，取消才會改成只在出錯時保留）
        </label>
      </SectionCard>

      <SectionCard title="✍️ 補充說明（選項涵蓋不到的細節，其他都用選的）">
        <textarea
          rows={2}
          placeholder="任何上面選項表達不到的補充…"
          value={additionalNotes}
          onChange={(e) => setAdditionalNotes(e.target.value)}
          style={{ width: "100%", resize: "vertical" }}
        />
      </SectionCard>

      <div className="card" style={{ marginBottom: 14 }}>
        <div style={{ marginBottom: 14 }}>
          <label style={{ fontSize: 12, display: "block", marginBottom: 4 }}>結果通知方式</label>
          <select
            value={notify}
            onChange={(e) => setNotify(e.target.value as "default" | "none")}
            style={{ width: "100%" }}
          >
            <option value="default">預設（Telegram）</option>
            <option value="none">不需要通知我</option>
          </select>
        </div>

        <button className="primary" onClick={submit} disabled={submitting || uploading || !!submitBlockReason()}>
          {submitting ? "送出中…" : "送出"}
        </button>

        {submitBlockReason() && (
          <p style={{ fontSize: 12, marginTop: 8, color: "#d9534f" }}>
            ⚠ 目前無法送出 — {submitBlockReason()}
          </p>
        )}

        {resultMsg && (
          <p className="muted" style={{ fontSize: 12, marginTop: 8 }}>
            {resultMsg}
          </p>
        )}
      </div>
    </div>
  );
}
