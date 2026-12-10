// 独立插件内实现的模块翻译，接口对齐上游 useModuleI18n / useI18n。
import { ref } from "vue";
import indexMsgs from "./i18n/locales/zh-CN/features/knowledge-base/index.json";
import detailMsgs from "./i18n/locales/zh-CN/features/knowledge-base/detail.json";
import documentMsgs from "./i18n/locales/zh-CN/features/knowledge-base/document.json";
import sharedMsgs from "./i18n/locales/zh-CN/core/shared.json";
const namespaces = {
  "core.shared": sharedMsgs,
  "features/knowledge-base/index": indexMsgs,
  "features/knowledge-base/detail": detailMsgs,
  "features/knowledge-base/document": documentMsgs,
};
export const locale = ref("zh-CN");
function lookup(obj, dotted) {
  return dotted.split(".").reduce((node, key) => (node == null ? node : node[key]), obj);
}
function interpolate(text, params) {
  if (typeof text !== "string") return text;
  return String(text).replace(/\{(\w+)\}/g, (raw, key) => (params && key in params ? String(params[key]) : raw));
}
export function useModuleI18n(namespace) {
  const messages = namespaces[namespace];
  if (!messages) throw new Error("未知翻译命名空间: " + namespace);
  const resolve = (dotted, params) => interpolate(lookup(messages, dotted), params);
  return { tm: resolve, t: resolve, locale };
}
export function useI18n() {
  return { locale, t: (dotted, params) => interpolate(lookup(namespaces["features/knowledge-base/detail"], dotted) ?? lookup(indexMsgs, dotted) ?? lookup(documentMsgs, dotted), params) };
}
