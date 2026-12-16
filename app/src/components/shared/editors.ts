// Where each kind's editor registers (registry.tsx): imported once by the item page. This module
// is listed in package.json "sideEffects", so the bundler keeps the page's bare import of it.
import { SharedDocEditor } from "@/components/living-doc/shared-doc-editor";
import { registerSharedEditor } from "./registry";

registerSharedEditor("doc", SharedDocEditor, { full: true });
