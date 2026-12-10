import { createPinia } from "pinia";
import { createApp } from "vue";

import "@fontsource/ibm-plex-mono/400.css";
import "@fontsource/ibm-plex-mono/500.css";
import "@fontsource/ibm-plex-mono/600.css";

import App from "./App.vue";
import { router } from "./router";
import "./ui/tokens.css";
import "./style.css";

createApp(App).use(createPinia()).use(router).mount("#app");
