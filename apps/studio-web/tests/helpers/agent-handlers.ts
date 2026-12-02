import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import vm from "node:vm";
import type { Node } from "typescript";

const require = createRequire(new URL("../../package.json", import.meta.url));
const ts: typeof import("typescript") = require("typescript");

export function readAgentComponent(fileName: string): string {
  return readFileSync(
    new URL(
      `../../src/app/(console)/w/[workspaceId]/agents/${fileName}`,
      import.meta.url,
    ),
    "utf8",
  );
}

export function readAgentWorkflow(fileName: string): string {
  return readFileSync(
    new URL(`../../src/features/agents/${fileName}`, import.meta.url),
    "utf8",
  );
}

export function getLayoutDependencies(source: string): string[] {
  const parsed = ts.createSourceFile(
    "page.tsx",
    source,
    ts.ScriptTarget.Latest,
    true,
    ts.ScriptKind.TSX,
  );
  const dependencies: string[][] = [];
  function visit(node: Node) {
    if (
      ts.isCallExpression(node) &&
      node.expression.getText(parsed) === "useLayoutEffect"
    ) {
      const array = node.arguments[1];
      assert.ok(array && ts.isArrayLiteralExpression(array));
      dependencies.push(array.elements.map((item) => item.getText(parsed)));
    }
    ts.forEachChild(node, visit);
  }
  visit(parsed);
  assert.equal(dependencies.length, 1);
  const result = dependencies[0];
  assert.ok(result);
  return result;
}

// Execute the current production handlers, including those moved into workflow hooks.
// React rendering and HTTP are outside this unit harness.
export function loadHandlers(
  context: Record<string, unknown>,
  names: string[],
  fileName = "page.tsx",
) {
  const sources = [readAgentComponent(fileName)];
  if (fileName === "page.tsx") {
    sources.push(
      ...[
        "use-agent-list.ts",
        "use-agent-publication.ts",
        "use-agent-promotion.ts",
      ].map(readAgentWorkflow),
    );
  }
  const declarations = new Map<string, string>();
  for (const source of sources) {
    const parsed = ts.createSourceFile(
      fileName,
      source,
      ts.ScriptTarget.Latest,
      true,
      ts.ScriptKind.TSX,
    );
    function visit(node: Node) {
      if (ts.isVariableStatement(node)) {
        for (const declaration of node.declarationList.declarations) {
          if (
            ts.isIdentifier(declaration.name) &&
            names.includes(declaration.name.text)
          ) {
            assert.ok(
              !declarations.has(declaration.name.text),
              `Duplicate handler ${declaration.name.text}`,
            );
            declarations.set(declaration.name.text, node.getText(parsed));
          }
        }
      }
      ts.forEachChild(node, visit);
    }
    visit(parsed);
  }
  assert.equal(
    declarations.size,
    names.length,
    `Expected handlers ${names.join(", ")}`,
  );
  const script =
    [...declarations.values()].join("\n") +
    `\nglobalThis.handlers = {${names.join(",")}};`;
  vm.createContext(context);
  vm.runInContext(
    ts.transpileModule(script, {
      compilerOptions: { target: ts.ScriptTarget.ES2022 },
    }).outputText,
    context,
  );
  return context.handlers as Record<string, (...args: unknown[]) => unknown>;
}
