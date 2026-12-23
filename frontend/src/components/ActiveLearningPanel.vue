<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { api, post, jobHeaders } from "../api/http";
import { jobLabels, statusTone, workLabels } from "../domain/status";

interface Experiment {
  id: string;
  name: string;
  dataset_id: string;
  budget: number;
  batch_size: number;
  seed: number;
  closed: boolean;
  initial_count: number;
  validation_count: number;
}
interface Job {
  id: string;
  status: string;
  errors?: { message: string }[];
  result?: Record<string, unknown>;
  split?: string;
  model_id?: string;
}
interface Round {
  id: string;
  number: number;
  strategy: string;
  model_id?: string;
  selected: number;
  accepted: number;
  active_seconds: number;
  matched: number;
  changed: number;
  unassisted: number;
  job: Job;
  training_job: Job | null;
  evaluation_job: Job | null;
}
interface Sample {
  item_id: string;
  rank: number;
  preview: string;
  score: number | null;
  reason: string;
  state: string;
}
interface Model {
  id: string;
  name: string;
  adapter: string;
}
const props = defineProps<{
  projectId: string;
  taskType: string;
  datasets: { id: string; name: string; status: string }[];
  datasetId: string;
  models: Model[];
  canManage: boolean;
  canAnnotate: boolean;
  experimentId: string;
}>();
const router = useRouter();
const base = `/projects/${props.projectId}/active-learning`;
const experiments = ref<Experiment[]>([]);
const detail = ref<
  | (Experiment & { used: number; rounds: Round[]; current_schema: boolean })
  | null
>(null);
const ready = computed(() =>
  props.datasets.filter((d) => d.status === "ready"),
);
const dataset = ref(""),
  name = ref(""),
  budget = ref(100),
  size = ref(20),
  seed = ref(42);
const strategy = ref("random"),
  model = ref(""),
  evalModel = ref(""),
  split = ref("val");
const checkpoint = ref(""),
  epochs = ref(3),
  batchSize = ref(8);
const busy = ref(false),
  error = ref(""),
  notice = ref(""),
  creating = ref(false);
const samples = ref<Sample[]>([]),
  offset = ref(0),
  roundId = ref("");
const pageSize = 20;
const selected = computed(() =>
  detail.value?.rounds.find((r) => r.id === roundId.value),
);
const open = computed(
  () => detail.value?.current_schema && !detail.value.closed,
);
const scoringModels = computed(() =>
  props.models.filter((m) => ["bert", "http", "yolo"].includes(m.adapter)),
);
const strategies: Record<string, string> = {
  random: "随机采样",
  least_confidence: "最低置信度",
  margin: "最小间隔",
  entropy: "最大熵",
};
const active = (j: Job | null) =>
  !!j && ["queued", "running", "cancel_requested"].includes(j.status);
const blocked = computed(() =>
  detail.value?.rounds.some((r) => active(r.job) || r.accepted < r.selected),
);
const remaining = computed(() =>
  detail.value ? detail.value.budget - detail.value.used : 0,
);
const loadingJobs = computed(() =>
  detail.value?.rounds.some((r) =>
    [r.job, r.training_job, r.evaluation_job].some(active),
  ),
);
const modelName = (id?: string) =>
  props.models.find((m) => m.id === id)?.name || id?.slice(0, 8);
let timer: number | undefined;
let pending: { fingerprint: string; headers: HeadersInit } | null = null;
async function action(fn: () => Promise<void>, silent = false) {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  if (!silent) notice.value = "";
  try {
    await fn();
  } catch (e) {
    error.value = (e as Error).message;
  } finally {
    busy.value = false;
  }
}
async function loadSamples(id: string, start = 0) {
  const rows = id
    ? await api<Sample[]>(
        `/active-rounds/${id}/samples?offset=${start}&limit=${pageSize}`,
      )
    : [];
  samples.value = rows;
  offset.value = start;
  roundId.value = id;
}
async function refresh(id = detail.value?.id, latest = false) {
  if (!id) return;
  const data = await api<NonNullable<typeof detail.value>>(
    `/active-learning/${id}`,
  );
  const keep =
    !latest &&
    detail.value?.id === id &&
    data.rounds.some((r) => r.id === roundId.value);
  const target = keep ? roundId.value : data.rounds[0]?.id || "";
  await loadSamples(target, keep ? offset.value : 0);
  detail.value = data;
}
async function load() {
  experiments.value = await api<Experiment[]>(base);
  const first =
    experiments.value.find((e) => e.id === props.experimentId) ||
    experiments.value[0];
  if (first) await refresh(first.id, true);
  else creating.value = props.canManage;
}
function prepare() {
  dataset.value =
    ready.value.find((d) => d.id === props.datasetId)?.id ||
    ready.value[0]?.id ||
    "";
  creating.value = true;
}
async function create() {
  const exp = await post<Experiment>(base, {
    name: name.value.trim(),
    dataset_id: dataset.value,
    budget: budget.value,
    batch_size: size.value,
    seed: seed.value,
  });
  experiments.value.unshift(exp);
  creating.value = false;
  name.value = "";
  strategy.value = "random";
  await refresh(exp.id, true);
}
async function enqueue(url: string, body: unknown) {
  const fingerprint = JSON.stringify([url, body]);
  if (pending?.fingerprint !== fingerprint)
    pending = { fingerprint, headers: jobHeaders() };
  await post(url, body, pending.headers);
  pending = null;
  notice.value = "任务已提交，可在后台任务中查看进度。";
  await refresh(detail.value?.id, url.endsWith("/rounds"));
}
async function close() {
  if (
    !detail.value ||
    !window.confirm(
      "结束实验后不能再发起采样、训练或评估。已有记录将保留，确定结束吗？",
    )
  )
    return;
  const updated = await post<Experiment>(
    `/active-learning/${detail.value.id}/close`,
  );
  experiments.value = experiments.value.map((e) =>
    e.id === updated.id ? updated : e,
  );
  await refresh();
}
async function claim() {
  const result = await post<{ item_id: string | null }>(
    `/projects/${props.projectId}/claims/next?round_id=${roundId.value}`,
  );
  if (!result.item_id) {
    notice.value = "暂时没有可领取的样本，可能正在标注或等待审核。";
    await refresh();
    return;
  }
  await router.push(
    `/annotate/${result.item_id}?round=${roundId.value}&learning=${detail.value!.id}`,
  );
}
watch(ready, () => {
  if (!ready.value.some((d) => d.id === dataset.value))
    dataset.value = ready.value[0]?.id || "";
});
onMounted(() => {
  prepare();
  creating.value = false;
  void action(load);
  timer = window.setInterval(() => {
    if (!document.hidden && loadingJobs.value)
      void action(() => refresh(), true);
  }, 3000);
});
onUnmounted(() => window.clearInterval(timer));
</script>

<template>
  <section class="learning stack">
    <div class="panel stack">
      <div class="row-between">
        <div>
          <h2>主动学习</h2>
          <p class="muted small">
            从未标注的训练集选样，审核后可用累计样本重新训练。
          </p>
        </div>
        <div class="inline-controls">
          <button
            class="btn"
            :disabled="busy"
            @click="action(() => (detail ? refresh() : load()))"
          >
            刷新
          </button>
          <button
            v-if="canManage"
            class="btn"
            :disabled="busy"
            @click="creating ? (creating = false) : prepare()"
          >
            {{ creating ? "收起" : "新建实验" }}
          </button>
        </div>
      </div>
      <p role="alert" v-if="error" class="error">{{ error }}</p>
      <p role="status" v-if="notice" class="notice">{{ notice }}</p>
      <form
        v-if="creating && canManage"
        class="stack"
        @submit.prevent="action(create)"
      >
        <p v-if="!ready.length" class="muted">
          请先在数据页发布数据版本，并在标签规范页发布规范。
        </p>
        <template v-else>
          <div class="form-grid">
            <label
              >实验名称<input
                v-model="name"
                required
                maxlength="100"
                placeholder="例如：客服分类 · 第一组"
            /></label>
            <label
              >已发布版本<select required v-model="dataset">
                <option value="">选择版本</option>
                <option v-for="d in ready" :key="d.id" :value="d.id">
                  {{ d.name }} · {{ d.id.slice(0, 8) }}
                </option>
              </select></label
            >
          </div>
          <div class="params">
            <label
              >新增预算（条）<input
                v-model.number="budget"
                type="number"
                min="1"
                max="1000000"
                required
            /></label>
            <label
              >每轮选样（条）<input
                v-model.number="size"
                type="number"
                min="1"
                max="1000"
                required
            /></label>
            <label
              >随机种子<input
                v-model.number="seed"
                type="number"
                min="0"
                max="2147483647"
                required
            /></label>
          </div>
          <p class="muted small">
            创建时固定已审核的训练和验证样本。如需按轮训练，请先审核至少一条 val
            样本。
          </p>
          <div>
            <button class="btn primary" :disabled="busy || !name.trim()">
              创建实验
            </button>
          </div>
        </template>
      </form>
      <label v-if="experiments.length"
        >当前实验
        <select
          :value="detail?.id"
          :disabled="busy"
          @change="
            action(() =>
              refresh(($event.target as HTMLSelectElement).value, true),
            )
          "
        >
          <option v-for="e in experiments" :value="e.id" :key="e.id">
            {{ e.name }} · {{ e.id.slice(0, 8) }}
            {{ e.closed ? "（已结束）" : "" }}
          </option>
        </select>
      </label>
      <p v-else-if="!busy && !creating" class="muted">
        暂无实验，项目负责人可创建实验。
      </p>
      <template v-if="detail">
        <div class="row-between">
          <strong
            >已选 {{ detail.used }} / {{ detail.budget }} 条 · 剩余
            {{ remaining }} 条</strong
          >
          <button
            v-if="canManage && !detail.closed"
            class="quiet"
            :disabled="busy || loadingJobs"
            @click="action(close)"
          >
            结束实验
          </button>
        </div>
        <progress
          :value="detail.used"
          :max="detail.budget"
          aria-label="选样预算"
        ></progress>
        <p class="muted small">
          {{ datasets.find((d) => d.id === detail?.dataset_id)?.name }} ·
          初始训练 {{ detail.initial_count }} 条 · 初始验证
          {{ detail.validation_count }} 条 · 每轮最多 {{ detail.batch_size }} 条
          · 种子 {{ detail.seed }}
        </p>
        <p v-if="!open" class="muted">
          {{
            detail.closed
              ? "实验已结束。"
              : "项目已切换标签规范，请创建新实验。"
          }}
        </p>
        <template v-else-if="canManage">
          <p v-if="!remaining">本实验选样预算已用完。</p>
          <p v-else-if="blocked" class="muted">
            请等待选样结束并完成全部入选样本的审核，再开始下一轮。
          </p>
          <form
            v-else
            class="stack"
            @submit.prevent="
              action(() =>
                enqueue('/active-learning/' + detail!.id + '/rounds', {
                  strategy,
                  model_id: strategy === 'random' ? null : model,
                }),
              )
            "
          >
            <div class="form-grid">
              <label
                >选样策略<select v-model="strategy">
                  <option value="random">随机采样</option>
                  <option value="least_confidence">最低置信度</option>
                  <template v-if="taskType === 'text_classification'"
                    ><option value="margin">最小间隔</option>
                    <option value="entropy">最大熵</option></template
                  >
                </select></label
              >
              <label v-if="strategy !== 'random'"
                >打分模型<select v-model="model" required>
                  <option value="">请选择可用模型</option>
                  <option v-for="m in scoringModels" :key="m.id" :value="m.id">
                    {{ m.name }}
                  </option>
                </select></label
              >
            </div>
            <p class="muted small" v-if="strategy === 'random'">
              无需模型，适合冷启动或对照实验。
            </p>
            <p class="muted small" v-else>
              将调用所选模型为候选训练池打分，可能产生费用。{{
                strategy === "least_confidence"
                  ? "需要有效的预测分数。"
                  : "需要返回完整类别概率。"
              }}
            </p>
            <div>
              <button
                class="btn primary"
                :disabled="busy || (strategy !== 'random' && !model)"
              >
                开始选样 · 最多 {{ Math.min(remaining, detail.batch_size) }} 条
              </button>
            </div>
          </form>
        </template>
      </template>
    </div>

    <article v-if="detail && selected" class="panel stack">
      <div class="row-between">
        <h2>选样记录</h2>
        <select
          aria-label="查看轮次"
          :value="roundId"
          :disabled="busy"
          @change="
            action(() =>
              loadSamples(($event.target as HTMLSelectElement).value),
            )
          "
        >
          <option v-for="r in detail.rounds" :key="r.id" :value="r.id">
            第 {{ r.number }} 轮 · {{ strategies[r.strategy] }} ·
            {{ jobLabels[r.job.status] }}
          </option>
        </select>
      </div>
      <div class="row-between">
        <span
          >已审核 {{ selected.accepted }} / {{ selected.selected }} 条
          {{
            selected.model_id ? " · " + modelName(selected.model_id) : ""
          }}</span
        >
        <span class="badge" :class="statusTone(selected.job.status)">{{
          jobLabels[selected.job.status]
        }}</span>
      </div>
      <p class="error" v-for="err in selected.job.errors" :key="err.message">
        {{ err.message }}
      </p>
      <template v-if="selected.selected">
        <p class="muted small">
          提交反馈 · 与模型一致 {{ selected.matched }} 次 · 已修改
          {{ selected.changed }} 次 · 无建议 {{ selected.unassisted }} 次 ·
          累计页面可见 {{ selected.active_seconds }} 秒
        </p>
        <div
          v-if="open && canAnnotate && selected.accepted < selected.selected"
        >
          <button class="btn primary" :disabled="busy" @click="action(claim)">
            领取本轮样本
          </button>
        </div>
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>排名</th>
                <th>样本</th>
                <th>选样依据</th>
                <th>优先分</th>
                <th>状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in samples" :key="s.item_id">
                <td>{{ s.rank }}</td>
                <td class="preview">{{ s.preview }}</td>
                <td>{{ s.reason }}</td>
                <td>{{ s.score?.toFixed(3) ?? "—" }}</td>
                <td>{{ workLabels[s.state] }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="selected.selected > pageSize" class="row-between">
          <button
            class="btn"
            :disabled="busy || !offset"
            @click="action(() => loadSamples(roundId, offset - pageSize))"
          >
            上一页
          </button>
          <span>第 {{ offset / pageSize + 1 }} 页</span>
          <button
            class="btn"
            :disabled="busy || offset + pageSize >= selected.selected"
            @click="action(() => loadSamples(roundId, offset + pageSize))"
          >
            下一页
          </button>
        </div>
        <template
          v-if="canManage && open && selected.accepted === selected.selected"
        >
          <details class="settings-details">
            <summary>用截至本轮的审核样本训练</summary>
            <p v-if="!detail.validation_count" class="muted">
              初始快照没有已审核的 val 样本，请准备验证数据后新建实验。
            </p>
            <form
              v-else
              class="stack"
              @submit.prevent="
                action(() =>
                  enqueue('/active-rounds/' + roundId + '/train', {
                    config: { checkpoint, epochs, batch_size: batchSize },
                  }),
                )
              "
            >
              <label
                >基础检查点<input
                  v-model.trim="checkpoint"
                  required
                  :placeholder="
                    taskType === 'image_detection'
                      ? '例如 yolo11n.pt'
                      : '例如 google-bert/bert-base-chinese'
                  "
              /></label>
              <div class="form-grid">
                <label
                  >训练轮数<input
                    type="number"
                    v-model.number="epochs"
                    required
                    min="1"
                    max="100"
                /></label>
                <label
                  >训练批量<input
                    type="number"
                    v-model.number="batchSize"
                    required
                    min="1"
                    max="128"
                /></label>
              </div>
              <div>
                <button
                  class="btn"
                  :disabled="busy || active(selected.training_job)"
                >
                  提交累计训练
                </button>
              </div>
            </form>
          </details>
          <details class="settings-details">
            <summary>独立评估已部署模型</summary>
            <form
              class="stack"
              @submit.prevent="
                action(() =>
                  enqueue('/active-rounds/' + roundId + '/evaluate', {
                    model_id: evalModel,
                    split,
                  }),
                )
              "
            >
              <div class="form-grid">
                <label
                  >评估模型<select v-model="evalModel" required>
                    <option value="">选择模型</option>
                    <option v-for="m in models" :key="m.id" :value="m.id">
                      {{ m.name }}
                    </option>
                  </select></label
                >
                <label
                  >评估划分<select v-model="split">
                    <option value="val">验证集 val</option>
                    <option value="test">最终测试集 test</option>
                  </select></label
                >
              </div>
              <p class="muted small">
                仅评估带隔离参考答案的数据。测试集留到最终报告使用，调用模型可能产生费用。
              </p>
              <div>
                <button
                  class="btn"
                  :disabled="busy || active(selected.evaluation_job)"
                >
                  提交独立评估
                </button>
              </div>
            </form>
          </details>
        </template>
        <div
          v-for="j in [selected.training_job, selected.evaluation_job].filter(
            (j): j is Job => !!j,
          )"
          :key="j.id"
        >
          <strong
            >{{
              j.split
                ? "评估 · " + j.split + " · " + modelName(j.model_id)
                : "累计训练"
            }}
            · {{ jobLabels[j.status] }}</strong
          >
          <p v-for="err in j.errors" :key="err.message" class="error">
            {{ err.message }}
          </p>
          <pre v-if="j.result">{{ JSON.stringify(j.result, null, 2) }}</pre>
        </div>
      </template>
    </article>
  </section>
</template>
<style scoped>
.learning {
  display: grid;
  gap: 18px;
  min-width: 0;
}
.learning .panel {
  min-width: 0;
}
.learning progress {
  width: 100%;
  height: 10px;
  accent-color: var(--primary);
}
.params {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 14px;
}
.learning .preview {
  max-width: 30em;
  white-space: normal;
  overflow-wrap: anywhere;
}
.learning select {
  max-width: 100%;
}
.learning pre {
  max-height: 260px;
  overflow: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
</style>
