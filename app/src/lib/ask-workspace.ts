"use client";

import { createContext, useContext } from "react";

// Embedded answers (for example, Insights) keep their own controls and layout.
export const AskWorkspace = createContext(false);
export const useAskWorkspace = () => useContext(AskWorkspace);
