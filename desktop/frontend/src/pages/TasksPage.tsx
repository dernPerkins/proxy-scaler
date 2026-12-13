import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { generationApi } from "../api/generation";
import StatusBadge from "../components/StatusBadge";
import { ORIGINAL_DPI, ORIGINAL_MODEL } from "../constants";
import { useProject } from "../context/ProjectContext";
import { useTourOnFirstView } from "../tutorial/tutorialStore";
import type { Task, TaskStatus, TaskType } from "../api/types";
import { toast } from "../toasts";

const STATUS_ORDER: TaskStatus[] = ["running", "pending", "done", "failed", "canceled"];

// The server's stored task type, as the Type column shows it.
const TASK_TYPE_LABELS: Record<TaskType, string> = {
  download: "Download",
  upscale: "Upscale",
  add: "Add",
};

export default function TasksPage() {
  const queryClient = useQueryClient();
  const project = useProject();
  useTourOnFirstView("tasks");

  // 2-3s refetchInterval replaces Streamlit's st.fragment(run_every=...)
  // autopolling — same cadence, no server push needed at this scale.
  const tasksQuery = useQuery({
    queryKey: ["tasks"],
    queryFn: () => generationApi.listTasks(),
    refetchInterval: 2000,
  });

  const workerQuery = useQuery({
    queryKey: ["worker-status"],
    queryFn: () => generationApi.workerStatus(),
    refetchInterval: 3000,
  });

  const invalidateTasks = () => queryClient.invalidateQueries({ queryKey: ["tasks"] });
  const failed = (what: string) => (err: Error) =>
    toast(`${what} failed: ${err.message}`, "err", { key: "tasks" });

  const cancelMutation = useMutation({
    mutationFn: (taskId: number) => generationApi.cancelTask(taskId),
    onSuccess: invalidateTasks,
    onError: failed("Cancel"),
  });

  const cancelAllMutation = useMutation({
    mutationFn: () => generationApi.cancelAllTasks(),
    onSuccess: invalidateTasks,
    onError: failed("Cancel all"),
  });

  const retryMutation = useMutation({
    mutationFn: (taskId: number) => generationApi.retryTask(taskId),
    onSuccess: invalidateTasks,
    onError: failed("Retry"),
  });

  // Retries every failed task whose model/dpi match what the current
  // project is actually configured to generate, not the PDF tab's
  // separate preferred_dpi — dpi_targets is what enqueue_decklist_entries
  // used to produce each task's own dpi in the first place. Failed
  // download tasks live under the (300, "original") sentinel, which can
  // never appear in the project's model/dpi_targets — a second scoped
  // call covers them.
  const retryAllMutation = useMutation({
    mutationFn: async () => {
      const tag = project.projectTag ?? "";
      const upscales = await generationApi.retryAllTasks(
        tag,
        project.settings.model,
        project.settings.dpi_targets,
      );
      const downloads = await generationApi.retryAllTasks(tag, ORIGINAL_MODEL, [
        ORIGINAL_DPI,
      ]);
      return { retried: upscales.retried + downloads.retried };
    },
    onSuccess: ({ retried }) => {
      toast(
        retried ? `Retried ${retried} task(s).` : "Nothing to retry for this project's model and DPIs.",
        retried ? "ok" : "info",
        { key: "tasks" },
      );
      void invalidateTasks();
    },
    onError: failed("Retry all"),
  });

  const tasks: Task[] = tasksQuery.data ?? [];
  const counts = tasks.reduce<Partial<Record<TaskStatus, number>>>((acc, t) => {
    acc[t.status] = (acc[t.status] ?? 0) + 1;
    return acc;
  }, {});

  const workerRunning = workerQuery.data?.running ?? false;
  const retryDisabledTitle = !workerRunning
    ? "Worker isn't running — restart the app before retrying"
    : undefined;

  return (
    <div className="page-bounded">
      <h2>Tasks</h2>

      <div className="summary-row" data-tour="tasks-summary" data-tour-fit>
        <span className="chip">
          Worker:{" "}
          {workerQuery.isLoading
            ? "checking…"
            : workerQuery.data?.held
              ? // Started but waiting for ResumeTasksPrompt's release —
                // "running" would misleadingly suggest progress.
                "held"
              : workerQuery.data?.running
                ? "running"
                : "not running"}
        </span>
        {/* Fixed status order rather than object-key order — otherwise the
            badges reshuffle position between polls as counts change. */}
        {STATUS_ORDER.filter((s) => counts[s]).map((s) => (
          <StatusBadge key={s} status={s}>
            {s}: {counts[s]}
          </StatusBadge>
        ))}
        {tasks.length === 0 && !tasksQuery.isLoading && (
          <span className="hint">No tasks yet.</span>
        )}
        <button
          className="btn-danger"
          onClick={() => cancelAllMutation.mutate()}
          disabled={!counts.pending || cancelAllMutation.isPending}
        >
          Cancel All
        </button>
        <button
          className="btn-sm"
          onClick={() => retryAllMutation.mutate()}
          disabled={!counts.failed || !workerRunning || retryAllMutation.isPending}
          title={retryDisabledTitle}
        >
          Retry All
        </button>
      </div>

      {tasksQuery.isLoading ? (
        <p className="hint">Loading…</p>
      ) : tasks.length > 0 ? (
        <div className="table-wrap panel" style={{ padding: "12px 4px" }} data-tour="tasks-table">
          <table>
            <thead>
              <tr>
                <th>Card</th>
                <th>Type</th>
                <th>DPI</th>
                <th>Model</th>
                <th>Status</th>
                <th>Error</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {tasks.map((task) => (
                <tr key={task.id}>
                  <td>
                    {task.card_name}
                    {task.face_label && (
                      <span className="variant-face" style={{ marginLeft: 6 }} title={task.face_name}>
                        {task.face_label}
                      </span>
                    )}
                  </td>
                  <td>
                    {task.task_type ? (
                      TASK_TYPE_LABELS[task.task_type]
                    ) : (
                      <span className="hint" title="Queued by an earlier version">
                        —
                      </span>
                    )}
                  </td>
                  <td className="mono">{task.dpi}</td>
                  {/* A download task has no upscale model — its sentinel
                      value is an implementation detail, not a model name. */}
                  <td className="mono">{task.model === ORIGINAL_MODEL ? "-" : task.model}</td>
                  <td>
                    <StatusBadge status={task.status} />
                  </td>
                  <td className="error-text">{task.error ?? ""}</td>
                  <td>
                    {task.status === "pending" && (
                      <button
                        className="btn-sm"
                        onClick={() => cancelMutation.mutate(task.id)}
                        disabled={cancelMutation.isPending}
                      >
                        Cancel
                      </button>
                    )}
                    {task.status === "failed" && (
                      <button
                        className="btn-sm"
                        onClick={() => retryMutation.mutate(task.id)}
                        disabled={retryMutation.isPending || !workerRunning}
                        title={retryDisabledTitle}
                      >
                        Retry
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </div>
  );
}
