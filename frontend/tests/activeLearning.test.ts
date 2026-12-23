import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import ActiveLearningPanel from "../src/components/ActiveLearningPanel.vue";
const mock = vi.hoisted(() => ({
  api: vi.fn(),
  post: vi.fn(),
  push: vi.fn(),
  count: 0,
}));
vi.mock("../src/api/http", () => ({
  api: mock.api,
  post: mock.post,
  jobHeaders: () => ({ "Idempotency-Key": "operation-" + ++mock.count }),
}));
vi.mock("vue-router", () => ({ useRouter: () => ({ push: mock.push }) }));
const props = {
  projectId: "p",
  datasetId: "d",
  experimentId: "",
  taskType: "text_classification",
  canManage: true,
  canAnnotate: true,
  datasets: [{ id: "d", status: "ready", name: "训练文本" }],
  models: [
    { id: "m", name: "BERT", adapter: "bert" },
    { id: "x", name: "聊天模型", adapter: "llm" },
  ],
};
const exp = {
  id: "e",
  name: "预算实验",
  budget: 10,
  batch_size: 3,
  seed: 42,
  used: 0,
  current_schema: true,
  closed: false,
  dataset_id: "d",
  initial_count: 0,
  validation_count: 1,
};
const batch = {
  id: "r",
  number: 1,
  strategy: "entropy",
  selected: 3,
  accepted: 0,
  job: { status: "succeeded" },
};
let data: any;
let view: ReturnType<typeof mount>;
beforeEach(() => {
  vi.clearAllMocks();
  data = { ...exp, rounds: [] };
  mock.api.mockImplementation(async (path: string) =>
    path.endsWith("/active-learning")
      ? [exp]
      : path.includes("/samples?")
        ? [
            {
              item_id: "i",
              rank: 1,
              preview: "售后咨询",
              score: 0.76,
              reason: "类别分布熵高",
              state: "unstarted",
            },
          ]
        : data,
  );
  mock.post.mockResolvedValue({ item_id: "i" });
});
afterEach(() => {
  view.unmount();
  vi.useRealTimers();
});
async function open(extra = {}) {
  view = mount(ActiveLearningPanel, { props: { ...props, ...extra } });
  await flushPromises();
}
it("creates the first experiment when published versions arrive after the panel opens", async () => {
  mock.api.mockResolvedValueOnce([]);
  mock.post.mockResolvedValueOnce(exp);
  await open({ datasets: [] });
  expect(view.text()).toContain("请先在数据页发布数据版本");
  await view.setProps({ datasets: props.datasets });
  const inputs = view.findAll("form input");
  await inputs[0]!.setValue("  预算实验  ");
  await inputs[1]!.setValue("10");
  await inputs[2]!.setValue("3");
  await view.get("form").trigger("submit");
  await flushPromises();
  expect(mock.post).toHaveBeenCalledWith("/projects/p/active-learning", {
    name: "预算实验",
    dataset_id: "d",
    budget: 10,
    batch_size: 3,
    seed: 42,
  });
  expect(view.text()).toContain("已选 0 / 10");
});
it("starts a model round with explicit strategy, retrying the same operation after network failure", async () => {
  await open();
  const strategy = view.findAll("select")[1]!;
  await strategy.setValue("entropy");
  expect(view.text()).not.toContain("聊天模型");
  await view.findAll("select")[2]!.setValue("m");
  mock.post.mockRejectedValueOnce(new Error("连接失败"));
  await view.get("form").trigger("submit");
  await flushPromises();
  expect(view.text()).toContain("连接失败");
  await view.get("form").trigger("submit");
  await flushPromises();
  expect(mock.post).toHaveBeenCalledWith(
    "/active-learning/e/rounds",
    { strategy: "entropy", model_id: "m" },
    expect.anything(),
  );
  expect(mock.post.mock.calls[0]![2]).toEqual(mock.post.mock.calls[1]![2]);
});
it("shows only supported image strategies and allows random cold start", async () => {
  await open({ taskType: "image_detection", models: [] });
  expect(view.text()).not.toContain("最大熵");
  expect(view.text()).not.toContain("最小间隔");
  await view.get("form").trigger("submit");
  await flushPromises();
  expect(mock.post).toHaveBeenCalledWith(
    "/active-learning/e/rounds",
    { strategy: "random", model_id: null },
    expect.anything(),
  );
});
it("allows annotators to claim ranked items without management controls", async () => {
  data.rounds = [batch];
  await open({ canManage: false });
  expect(view.text()).not.toContain("新建实验");
  expect(view.text()).toContain("售后咨询");
  await view.get("button.primary").trigger("click");
  await flushPromises();
  expect(mock.post).toHaveBeenCalledWith("/projects/p/claims/next?round_id=r");
  expect(mock.push).toHaveBeenCalledWith("/annotate/i?round=r&learning=e");
});
it("refreshes an in-flight job, then exposes cumulative training and held-out evaluation", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  data.rounds = [{ ...batch, selected: 0, job: { status: "running" } }];
  await open();
  expect(view.text()).toContain("处理中");
  data = { ...data, rounds: [{ ...batch, accepted: 3 }], used: 3 };
  await vi.advanceTimersByTimeAsync(3000);
  await flushPromises();
  expect(view.text()).toContain("已审核 3 / 3");
  const forms = view.findAll("details form");
  await forms[0]!.get("input").setValue("bert-test");
  await forms[0]!.trigger("submit");
  await flushPromises();
  expect(mock.post).toHaveBeenCalledWith(
    "/active-rounds/r/train",
    { config: { checkpoint: "bert-test", epochs: 3, batch_size: 8 } },
    expect.anything(),
  );
  await forms[1]!.get("select").setValue("m");
  await forms[1]!.trigger("submit");
  await flushPromises();
  expect(mock.post).toHaveBeenCalledWith(
    "/active-rounds/r/evaluate",
    { model_id: "m", split: "val" },
    expect.anything(),
  );
});
