import { createRoot } from "react-dom/client";
import "@svar-ui/react-filemanager/all.css";
import "highlight.js/styles/github.css";
import "./styles.css";
import App from "./App.jsx";

createRoot(document.getElementById("root")).render(<App />);
