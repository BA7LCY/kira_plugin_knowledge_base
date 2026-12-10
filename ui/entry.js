import { createApp } from "vue";
import { createRouter, createWebHashHistory } from "vue-router";
import { createVuetify } from "vuetify";
import "vuetify/styles";
import { zhHans } from "vuetify/locale";
import "@mdi/font/css/materialdesignicons.css";
import App from "./App.vue";
import KBList from "./views/knowledge-base/KBList.vue";
import KBDetail from "./views/knowledge-base/KBDetail.vue";
import DocumentDetail from "./views/knowledge-base/DocumentDetail.vue";

// 路由名与上游 NativeKB* 一致；hash 模式便于插件静态页刷新后不丢路径。
const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: "/", name: "NativeKBList", component: KBList },
    { path: "/:kbId", name: "NativeKBDetail", component: KBDetail, props: true },
    { path: "/:kbId/document/:docId", name: "NativeDocumentDetail", component: DocumentDetail, props: true },
  ],
});

createApp(App)
  .use(router)
  .use(
    createVuetify({
      // 表格脚注、空状态等 Vuetify 内置文案使用简体中文，缺项回退英文。
      locale: { locale: "zhHans", fallback: "en", messages: { zhHans } },
      theme: {
        defaultTheme: matchMedia("(prefers-color-scheme:dark)").matches
          ? "dark"
          : "light",
        themes: { light: { colors: { primary: "#35798b" } } },
      },
    }),
  )
  .mount("#app");
