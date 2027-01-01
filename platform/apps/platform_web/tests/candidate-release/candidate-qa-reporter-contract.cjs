/* eslint @typescript-eslint/no-require-imports: "off" -- This contract runs as CommonJS. */
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const path = require("node:path");
const typescript = require("typescript");
const Reporter = require("./candidate-qa-reporter.cjs");

const bundledImageRedirect = (overrides = {}) => ({
  routeKey: "hero_image_api",
  sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/heroes/Lady%20Geist.png",
  location: "/assets/heroes/Lady_Geist.png",
  rankAssetVersion: "20260731-1",
  requestOrigin: "https://old-sparky.com",
  method: "GET",
  resourceType: "image",
  isNavigation: false,
  status: 307,
  redirectedFrom: false,
  ...overrides,
});
assert.equal(Reporter.isApprovedSameOriginBundledGameAssetRedirect(bundledImageRedirect()), true);
assert.equal(Reporter.isApprovedSameOriginBundledGameAssetRedirect(bundledImageRedirect({
  routeKey: "rank_image_api",
  sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/ranks/Initiate.webp?v=20260731-1",
  location: "/assets/ranks/Initiate.webp",
})), true);
for (const invalidRedirect of [
  bundledImageRedirect({ routeKey: "api" }),
  bundledImageRedirect({ location: "https://assets.example.invalid/Lady_Geist.png" }),
  bundledImageRedirect({ location: "/assets/heroes/../private.png" }),
  bundledImageRedirect({ location: "/assets/heroes/Lady_Geist.png?private=1" }),
  bundledImageRedirect({ location: "https://user:pass@old-sparky.com/assets/heroes/Lady_Geist.png" }),
  bundledImageRedirect({ method: "POST" }),
  bundledImageRedirect({ resourceType: "fetch" }),
  bundledImageRedirect({ isNavigation: true }),
  bundledImageRedirect({ status: 308 }),
  bundledImageRedirect({ redirectedFrom: true }),
  bundledImageRedirect({ sourceUrl: "https://other.invalid/api/v1/content/game-assets/heroes/Lady%20Geist.png" }),
  bundledImageRedirect({ sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/ranks/Initiate.webp" }),
  bundledImageRedirect({ sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/heroes/Lady%20Geist.png?v=20260731-1" }),
  bundledImageRedirect({ sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/heroes/Lady%20Geist.png#asset" }),
  bundledImageRedirect({ routeKey: "rank_image_api", sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/ranks/Initiate.webp?v=20260731-2", location: "/assets/ranks/Initiate.webp" }),
  bundledImageRedirect({ routeKey: "rank_image_api", sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/ranks/Initiate.webp?v=20260731-1&v=20260731-1", location: "/assets/ranks/Initiate.webp" }),
  bundledImageRedirect({ routeKey: "rank_image_api", sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/ranks/Initiate.webp?v=20260731-1#asset", location: "/assets/ranks/Initiate.webp" }),
  bundledImageRedirect({ routeKey: "rank_image_api", sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/ranks/Initiate.webp?v=20260731-1", location: "/assets/ranks/Initiate.webp#asset" }),
  bundledImageRedirect({ routeKey: "rank_image_api", sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/ranks/Initiate.webp?v=20260731-1", location: "/assets/ranks/Initiate.webp?asset=1" }),
  bundledImageRedirect({ routeKey: "rank_image_api", rankAssetVersion: "20260731-2", sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/ranks/Initiate.webp?v=20260731-1", location: "/assets/ranks/Initiate.webp" }),
  bundledImageRedirect({ routeKey: "rank_image_api", sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/ranks/Initiate.webp?v=20260731-1", location: "/assets/heroes/Lady_Geist.png" }),
]) {
  assert.equal(Reporter.isApprovedSameOriginBundledGameAssetRedirect(invalidRedirect), false);
}

const publicRequired = [
  "candidate:artifact-identity",
  "candidate:anonymous-public-routes",
  "candidate:public-content-rendering",
];
const publicProjects = ["desktop-chromium", "pixel-5-chromium", "iphone-13-webkit"];
const required = [
  ...publicProjects.flatMap((project) => publicRequired.map((journey) => `${journey}@${project}`)),
  "candidate:user-workflow@desktop-chromium",
];
const candidateSourceFile = path.resolve(__dirname, "candidate-acceptance.spec.ts");
const candidateAcceptanceSource = fs.readFileSync(candidateSourceFile, "utf8");
const candidateReporterSource = fs.readFileSync(path.resolve(__dirname, "candidate-qa-reporter.cjs"), "utf8");
const homeHydrationMarker = 'next-route-announcer[name="next-route-announcer"] #__next-route-announcer__[role="alert"]';
const homeHydrationCheck = `await expect(page.locator('${homeHydrationMarker}')).toHaveCount(1);`;
function candidateNavigationDrainContractFailure(source) {
  const parsed = typescript.createSourceFile(
    "candidate-acceptance.spec.ts",
    source,
    typescript.ScriptTarget.Latest,
    true,
    typescript.ScriptKind.TS,
  );
  if (parsed.parseDiagnostics.length > 0) return "source_parse_error";
  const isIdentifier = (node, name) => typescript.isIdentifier(node) && node.text === name;
  const unwrap = (node) => {
    let current = node;
    while (typescript.isParenthesizedExpression(current)
      || typescript.isNonNullExpression(current)
      || typescript.isAsExpression(current)
      || typescript.isTypeAssertionExpression(current)) current = current.expression;
    return current;
  };
  const callNamed = (node, name) => {
    const current = unwrap(node);
    return typescript.isCallExpression(current)
      && isIdentifier(unwrap(current.expression), name)
      ? current
      : null;
  };
  const awaitedCall = (statement, name) => {
    if (!typescript.isExpressionStatement(statement)) return null;
    const expression = unwrap(statement.expression);
    return typescript.isAwaitExpression(expression) ? callNamed(expression.expression, name) : null;
  };
  const directCalls = (statements, name) => statements.flatMap((statement, index) => {
    const calls = [];
    const expressionCall = awaitedCall(statement, name);
    if (expressionCall) calls.push(expressionCall);
    if (typescript.isVariableStatement(statement)) {
      for (const declaration of statement.declarationList.declarations) {
        const initializer = declaration.initializer && unwrap(declaration.initializer);
        const call = initializer && typescript.isAwaitExpression(initializer)
          ? callNamed(initializer.expression, name)
          : null;
        if (call) calls.push(call);
      }
    }
    return calls.map((call) => ({ index, call, statement }));
  });
  const nestedCalls = (statements, name) => {
    const calls = [];
    const visit = (node, index) => {
      const call = callNamed(node, name);
      if (call) calls.push({ index, call });
      typescript.forEachChild(node, (child) => visit(child, index));
    };
    statements.forEach((statement, index) => visit(statement, index));
    return calls;
  };
  const containsEarlyExit = (statement) => {
    let found = false;
    const visit = (node) => {
      if (node !== statement && typescript.isFunctionLike(node)) return;
      if (typescript.isReturnStatement(node) || typescript.isThrowStatement(node)) {
        found = true;
        return;
      }
      typescript.forEachChild(node, visit);
    };
    visit(statement);
    return found;
  };
  const hasPriorTermination = (statements, beforeIndex) => statements
    .slice(0, beforeIndex)
    .some(containsEarlyExit);
  const isPageTrue = (call, checkpoint) => call.arguments.length === 3
    && isIdentifier(unwrap(call.arguments[0]), "page")
    && unwrap(call.arguments[1]).kind === typescript.SyntaxKind.TrueKeyword
    && typescript.isStringLiteral(unwrap(call.arguments[2]))
    && unwrap(call.arguments[2]).text === checkpoint;
  const isPageNavigation = (call) => call.arguments.length >= 2
    && isIdentifier(unwrap(call.arguments[0]), "page")
    && typescript.isStringLiteral(unwrap(call.arguments[1]))
    && unwrap(call.arguments[1]).text === "navigation";
  const navigationCalls = (root) => {
    const calls = [];
    const visit = (node) => {
      if (
        typescript.isCallExpression(node)
        && typescript.isPropertyAccessExpression(unwrap(node.expression))
        && ["goto", "reload"].includes(unwrap(node.expression).name.text)
      ) calls.push(node);
      typescript.forEachChild(node, visit);
    };
    for (const node of Array.isArray(root) ? root : [root]) visit(node);
    return calls;
  };
  const isPageHardNavigation = (call, method, pageName = "page") => {
    const expression = unwrap(call.expression);
    return typescript.isPropertyAccessExpression(expression)
      && expression.name.text === method
      && isIdentifier(unwrap(expression.expression), pageName);
  };
  const isDescendantOf = (node, ancestor) => {
    for (let current = node.parent; current; current = current.parent) {
      if (current === ancestor) return true;
    }
    return false;
  };
  const navigationScopeFailure = (statements, scope, ignoredSoftNavigation = null) => {
    const wrappers = [];
    const visit = (node) => {
      if (typescript.isCallExpression(node)) {
        const pageDeparture = callNamed(node, "withCandidatePageDeparture");
        const publicDeparture = callNamed(node, "withCandidatePublicPageNavigation");
        if (
          pageDeparture
          && node.arguments.length >= 3
          && typescript.isStringLiteral(unwrap(node.arguments[1]))
          && unwrap(node.arguments[1]).text === "navigation"
        ) {
          wrappers.push({ call: node, callback: node.arguments[2] });
        } else if (publicDeparture && node !== ignoredSoftNavigation) {
          wrappers.push({ call: node, callback: node.arguments[2] });
        }
      }
      typescript.forEachChild(node, visit);
    };
    for (const statement of statements) visit(statement);
    for (const { call, callback } of wrappers) {
      if (
        !callback
        || !call.parent
        || !typescript.isAwaitExpression(call.parent)
        || call.parent.expression !== call
        || navigationCalls(callback).length === 0
      ) return `${scope}_navigation_callback_missing`;
    }
    if (navigationCalls(statements).some((navigation) => (
      !wrappers.some(({ callback }) => callback && isDescendantOf(navigation, callback))
    ))) return `${scope}_navigation_unwrapped`;
    return null;
  };

  const navigationWrapper = parsed.statements.find((statement) => (
    typescript.isFunctionDeclaration(statement)
    && statement.name
    && statement.name.text === "withCandidatePublicPageNavigation"
    && statement.body
  ));
  if (!navigationWrapper?.body) return "navigation_wrapper_missing";
  const wrapperPrepareCalls = [];
  const wrapperDepartureCalls = [];
  const visitNavigationWrapper = (node) => {
    if (typescript.isCallExpression(node)) {
      if (callNamed(node, "prepare")) wrapperPrepareCalls.push(node);
      if (callNamed(node, "withCandidatePageDeparture")) wrapperDepartureCalls.push(node);
    }
    typescript.forEachChild(node, visitNavigationWrapper);
  };
  visitNavigationWrapper(navigationWrapper.body);
  const isDirectlyAwaited = (call) => (
    call.parent
    && typescript.isAwaitExpression(call.parent)
    && call.parent.expression === call
  );
  if (wrapperPrepareCalls.length !== 1 || !isDirectlyAwaited(wrapperPrepareCalls[0])) {
    return "navigation_wrapper_prepare_missing_or_unawaited";
  }
  if (wrapperDepartureCalls.length !== 1 || !isDirectlyAwaited(wrapperDepartureCalls[0])) {
    return "navigation_wrapper_departure_missing_or_unawaited";
  }
  if (wrapperPrepareCalls[0].getStart() >= wrapperDepartureCalls[0].getStart()) {
    return "navigation_wrapper_prepare_order";
  }

  const helper = parsed.statements.find((statement) => (
    typescript.isFunctionDeclaration(statement)
    && statement.name
    && statement.name.text === "expectRenderedPublicPatch"
  ));
  if (!helper || !helper.body) return "helper_missing";
  const helperDrain = directCalls(helper.body.statements, "settleCandidatePendingRscFetchesBeforeNavigation");
  const helperDeparture = directCalls(helper.body.statements, "withCandidatePageDeparture");
  if (helperDrain.length !== 1) return "helper_drain_missing_or_ambiguous";
  if (!isPageTrue(helperDrain[0].call, "public_content_detail_navigation")) return "helper_drain_arguments";
  if (helperDeparture.length !== 1 || !isPageNavigation(helperDeparture[0].call)) {
    return "helper_navigation_missing_or_ambiguous";
  }
  const helperNavigationCallback = unwrap(helperDeparture[0].call.arguments[2]);
  if (!typescript.isArrowFunction(helperNavigationCallback)) return "helper_navigation_callback_missing";
  const helperNavigations = navigationCalls(helperNavigationCallback.body);
  if (helperNavigations.length !== 1 || !isPageHardNavigation(helperNavigations[0], "goto")) {
    return "helper_navigation_callback_missing";
  }
  if (
    helperDrain[0].index >= helperDeparture[0].index
    || hasPriorTermination(helper.body.statements, helperDrain[0].index)
    || helper.body.statements
      .slice(helperDrain[0].index + 1, helperDeparture[0].index)
      .some(containsEarlyExit)
  ) return "helper_drain_order";
  const helperNavigationFailure = navigationScopeFailure(helper.body.statements, "helper");
  if (helperNavigationFailure) return helperNavigationFailure;

  const publicTest = parsed.statements.flatMap((statement) => {
    if (!typescript.isExpressionStatement(statement)) return [];
    const call = callNamed(statement.expression, "test");
    if (
      !call
      || call.arguments.length < 2
      || !typescript.isStringLiteral(call.arguments[0])
      || call.arguments[0].text !== "candidate:public-content-rendering"
      || !typescript.isArrowFunction(call.arguments[1])
      || !typescript.isBlock(call.arguments[1].body)
    ) return [];
    return [call.arguments[1].body];
  });
  if (publicTest.length !== 1) return "public_test_missing_or_ambiguous";
  const testStatements = publicTest[0].statements;
  const testDrain = directCalls(testStatements, "settleCandidatePendingRscFetchesBeforeNavigation");
  if (testDrain.length !== 1) return "public_test_drain_missing_or_ambiguous";
  if (!isPageTrue(testDrain[0].call, "public_content_detail_navigation")) return "public_test_drain_arguments";

  const publicDepartures = directCalls(testStatements, "withCandidatePageDeparture")
    .filter(({ call }) => isPageNavigation(call));
  if (publicDepartures.length !== 1) return "public_test_navigation_missing_or_ambiguous";
  const firstNavigation = publicDepartures[0];
  const publicNavigationCallback = unwrap(firstNavigation.call.arguments[2]);
  if (!typescript.isArrowFunction(publicNavigationCallback)) return "public_test_navigation_callback_missing";
  const publicNavigations = navigationCalls(publicNavigationCallback.body);
  if (publicNavigations.length !== 1 || !isPageHardNavigation(publicNavigations[0], "goto")) {
    return "public_test_navigation_callback_missing";
  }
  if (
    testDrain[0].index >= firstNavigation.index
    || hasPriorTermination(testStatements, testDrain[0].index)
    || testStatements.slice(testDrain[0].index + 1, firstNavigation.index).some(containsEarlyExit)
  ) return "public_test_drain_order";
  const publicNavigationFailure = navigationScopeFailure(testStatements, "public_test");
  if (publicNavigationFailure) return publicNavigationFailure;

  const detailsLoop = testStatements.find((statement) => {
    if (!typescript.isForOfStatement(statement)) return false;
    const initializer = statement.initializer;
    if (!typescript.isVariableDeclarationList(initializer) || initializer.declarations.length !== 1) {
      return false;
    }
    const detailName = initializer.declarations[0].name;
    if (!typescript.isIdentifier(detailName) || !isIdentifier(unwrap(statement.expression), "details")) {
      return false;
    }
    const bodyStatements = typescript.isBlock(statement.statement)
      ? statement.statement.statements
      : [statement.statement];
    const renderedCalls = bodyStatements.flatMap((bodyStatement) => {
      const call = awaitedCall(bodyStatement, "expectRenderedPublicPatch");
      return call ? [call] : [];
    });
    return renderedCalls.length === 1
      && renderedCalls[0].arguments.length === 2
      && isIdentifier(unwrap(renderedCalls[0].arguments[0]), "page")
      && isIdentifier(unwrap(renderedCalls[0].arguments[1]), detailName.text);
  });
  if (!detailsLoop || testStatements.indexOf(detailsLoop) >= firstNavigation.index) {
    return "public_test_details_loop";
  }

  const anonymousTest = parsed.statements.flatMap((statement) => {
    if (!typescript.isExpressionStatement(statement)) return [];
    const call = callNamed(statement.expression, "test");
    if (
      !call
      || call.arguments.length < 2
      || !typescript.isStringLiteral(call.arguments[0])
      || call.arguments[0].text !== "candidate:anonymous-public-routes"
      || !typescript.isArrowFunction(call.arguments[1])
      || !typescript.isBlock(call.arguments[1].body)
    ) return [];
    return [call.arguments[1].body];
  });
  if (anonymousTest.length !== 1) return "anonymous_test_missing_or_ambiguous";
  const anonymousStatements = anonymousTest[0].statements;
  const anonymousNavigations = directCalls(
    anonymousStatements,
    "withCandidatePublicPageNavigation",
  );
  const allAnonymousNavigations = nestedCalls(
    anonymousStatements,
    "withCandidatePublicPageNavigation",
  );
  const activePageHardNavigations = [
    ["tournament_list_navigation", "goto"],
    ["tournament_detail_navigation", "goto"],
    ["home_reset_navigation", "goto"],
    ["tournament_hard_reload", "reload"],
  ];
  const freshPageNavigations = [
    ["home_mobile_navigation", "page", "goto"],
    ["home_desktop_navigation", "page", "goto"],
    ["bracket_navigation", "bracketPage", "goto"],
  ];
  const expectedAnonymousCheckpoints = new Set([
    ...activePageHardNavigations.map(([checkpoint]) => checkpoint),
    ...freshPageNavigations.map(([checkpoint]) => checkpoint),
    "tournament_link_click",
    "admin_navigation",
  ]);
  const observedAnonymousCheckpoints = allAnonymousNavigations.map(({ call }) => (
    call.arguments.length >= 2 && typescript.isStringLiteral(unwrap(call.arguments[1]))
      ? unwrap(call.arguments[1]).text
      : null
  ));
  if (
    allAnonymousNavigations.length !== expectedAnonymousCheckpoints.size
    || observedAnonymousCheckpoints.some((checkpoint) => !expectedAnonymousCheckpoints.has(checkpoint))
    || new Set(observedAnonymousCheckpoints).size !== expectedAnonymousCheckpoints.size
  ) return "anonymous_navigation_checkpoint_set";
  const anonymousDirectPageDepartures = nestedCalls(
    anonymousStatements,
    "withCandidatePageDeparture",
  ).filter(({ call }) => (
    call.arguments.length >= 2
    && typescript.isStringLiteral(unwrap(call.arguments[1]))
    && unwrap(call.arguments[1]).text === "navigation"
  ));
  if (anonymousDirectPageDepartures.length !== 0) return "anonymous_unlisted_page_departure";
  const softLinkNavigations = anonymousNavigations.filter(({ call }) => (
    call.arguments.length >= 2
    && typescript.isStringLiteral(unwrap(call.arguments[1]))
    && unwrap(call.arguments[1]).text === "tournament_link_click"
  ));
  if (softLinkNavigations.length !== 1) return "anonymous_tournament_link_click_missing_or_ambiguous";
  const { call: softLink, index: softLinkIndex } = softLinkNavigations[0];
  if (hasPriorTermination(anonymousStatements, softLinkIndex)) {
    return "anonymous_tournament_link_click_unreachable";
  }
  for (const [checkpoint, method] of activePageHardNavigations) {
    const matches = anonymousNavigations.filter(({ call }) => (
      call.arguments.length >= 2
      && typescript.isStringLiteral(unwrap(call.arguments[1]))
      && unwrap(call.arguments[1]).text === checkpoint
    ));
    if (matches.length !== 1) {
      return `anonymous_${checkpoint}_navigation_missing_or_ambiguous`;
    }
    const { call, index } = matches[0];
    if (!isIdentifier(unwrap(call.arguments[0]), "page")) {
      return `anonymous_${checkpoint}_page_binding`;
    }
    if (hasPriorTermination(anonymousStatements, index)) {
      return `anonymous_${checkpoint}_navigation_unreachable`;
    }
    if (call.arguments.length !== 4) {
      return `anonymous_${checkpoint}_drain_missing`;
    }
    const navigationCallback = unwrap(call.arguments[2]);
    if (!typescript.isArrowFunction(navigationCallback)) {
      return `anonymous_${checkpoint}_navigation_callback`;
    }
    const navigation = navigationCalls(navigationCallback.body);
    if (navigation.length !== 1) {
      return `anonymous_${checkpoint}_navigation_callback`;
    }
    const navigationExpression = unwrap(navigation[0].expression);
    if (
      !typescript.isPropertyAccessExpression(navigationExpression)
      || navigationExpression.name.text !== method
      || !isIdentifier(unwrap(navigationExpression.expression), "page")
    ) return `anonymous_${checkpoint}_navigation_callback`;
    const prepareCallback = unwrap(call.arguments[3]);
    if (!typescript.isArrowFunction(prepareCallback)) {
      return `anonymous_${checkpoint}_drain_missing`;
    }
    const drainCall = callNamed(
      unwrap(prepareCallback.body),
      "settleCandidatePendingRscFetchesBeforeNavigation",
    );
    if (!drainCall) return `anonymous_${checkpoint}_drain_missing`;
    if (!isPageTrue(drainCall, checkpoint)) return `anonymous_${checkpoint}_drain_arguments`;
  }
  for (const [checkpoint, pageName, method] of freshPageNavigations) {
    const matches = anonymousNavigations.filter(({ call }) => (
      call.arguments.length >= 2
      && typescript.isStringLiteral(unwrap(call.arguments[1]))
      && unwrap(call.arguments[1]).text === checkpoint
    ));
    if (matches.length !== 1) return `anonymous_${checkpoint}_navigation_missing_or_ambiguous`;
    const { call, index } = matches[0];
    if (hasPriorTermination(anonymousStatements, index)) return `anonymous_${checkpoint}_navigation_unreachable`;
    if (call.arguments.length !== 3 || !isIdentifier(unwrap(call.arguments[0]), pageName)) {
      return `anonymous_${checkpoint}_fresh_page_binding`;
    }
    const callback = unwrap(call.arguments[2]);
    if (!typescript.isArrowFunction(callback)) return `anonymous_${checkpoint}_navigation_callback`;
    const navigations = navigationCalls(callback.body);
    if (navigations.length !== 1 || !isPageHardNavigation(navigations[0], method, pageName)) {
      return `anonymous_${checkpoint}_navigation_callback`;
    }
  }
  const adminNavigations = allAnonymousNavigations.filter(({ call }) => (
    call.arguments.length >= 2
    && typescript.isStringLiteral(unwrap(call.arguments[1]))
    && unwrap(call.arguments[1]).text === "admin_navigation"
  ));
  if (adminNavigations.length !== 1) return "anonymous_admin_navigation_missing_or_ambiguous";
  const adminNavigation = adminNavigations[0].call;
  if (adminNavigation.arguments.length !== 3 || !isIdentifier(unwrap(adminNavigation.arguments[0]), "createdAdminPage")) {
    return "anonymous_admin_navigation_fresh_page_binding";
  }
  const adminNavigationCallback = unwrap(adminNavigation.arguments[2]);
  if (!typescript.isArrowFunction(adminNavigationCallback)) return "anonymous_admin_navigation_callback";
  const adminNavigationCalls = navigationCalls(adminNavigationCallback.body);
  if (adminNavigationCalls.length !== 1 || !isPageHardNavigation(adminNavigationCalls[0], "goto", "createdAdminPage")) {
    return "anonymous_admin_navigation_callback";
  }
  if (softLink.arguments.length !== 3) return "anonymous_tournament_link_click_arguments";
  if (!isIdentifier(unwrap(softLink.arguments[0]), "page")) {
    return "anonymous_tournament_link_click_page_binding";
  }
  let visibleLinkAssertions = 0;
  const visitVisibleLinkAssertions = (node) => {
    if (typescript.isCallExpression(node)) {
      const expression = unwrap(node.expression);
      if (typescript.isPropertyAccessExpression(expression)
        && expression.name.text === "toBeVisible"
        && isDirectlyAwaited(node)
        && callNamed(expression.expression, "expect")?.arguments.length === 1
        && isIdentifier(unwrap(callNamed(expression.expression, "expect").arguments[0]), "tournamentNavigationLink")) {
        visibleLinkAssertions += 1;
      }
    }
    typescript.forEachChild(node, visitVisibleLinkAssertions);
  };
  anonymousStatements.slice(0, softLinkIndex).forEach(visitVisibleLinkAssertions);
  if (visibleLinkAssertions !== 1) return "anonymous_tournament_link_not_visible";
  const softLinkCallback = unwrap(softLink.arguments[2]);
  if (!typescript.isArrowFunction(softLinkCallback) || !typescript.isBlock(softLinkCallback.body)) {
    return "anonymous_tournament_link_click_callback";
  }
  let awaitedTournamentLinkFocuses = 0;
  let awaitedTournamentLinkFocus = null;
  let awaitedEnterActivations = 0;
  let awaitedEnterActivation = null;
  let pointerActivations = 0;
  const visitSoftLinkCallback = (node) => {
    if (typescript.isCallExpression(node)) {
      const expression = unwrap(node.expression);
      if (typescript.isPropertyAccessExpression(expression)) {
        const receiver = unwrap(expression.expression);
        if (expression.name.text === "focus"
          && isIdentifier(receiver, "tournamentNavigationLink")
          && isDirectlyAwaited(node)) {
          awaitedTournamentLinkFocuses += 1;
          awaitedTournamentLinkFocus = node;
        }
        if (expression.name.text === "click") pointerActivations += 1;
        if (expression.name.text === "press"
          && typescript.isPropertyAccessExpression(receiver)
          && receiver.name.text === "keyboard"
          && isIdentifier(unwrap(receiver.expression), "page")
          && node.arguments.length === 1
          && typescript.isStringLiteral(unwrap(node.arguments[0]))
          && unwrap(node.arguments[0]).text === "Enter"
          && isDirectlyAwaited(node)) {
          awaitedEnterActivations += 1;
          awaitedEnterActivation = node;
        }
      }
    }
    typescript.forEachChild(node, visitSoftLinkCallback);
  };
  visitSoftLinkCallback(softLinkCallback.body);
  if (awaitedTournamentLinkFocuses !== 1
    || awaitedEnterActivations !== 1
    || pointerActivations !== 0
    || !awaitedTournamentLinkFocus
    || !awaitedEnterActivation
    || awaitedTournamentLinkFocus.getStart() >= awaitedEnterActivation.getStart()
    || navigationCalls(softLinkCallback.body).length !== 0) {
    return "anonymous_tournament_link_click_callback";
  }
  const softLinkDrain = directCalls(anonymousStatements, "settleCandidateContextRscFetchesBeforeNavigation")
    .filter(({ call, index }) => index < softLinkIndex
      && call.arguments.length === 2
      && isIdentifier(unwrap(call.arguments[0]), "anonymous")
      && typescript.isStringLiteral(unwrap(call.arguments[1]))
      && unwrap(call.arguments[1]).text === "tournament_list_navigation");
  if (softLinkDrain.length !== 1) return "anonymous_tournament_link_click_prepare_missing";
  const previousNavigation = anonymousNavigations.findLast(({ index }) => index < softLinkIndex);
  if (!previousNavigation) return "anonymous_tournament_link_hydration_missing";
  const hardReload = anonymousNavigations.find(({ call }) => unwrap(call.arguments[1]).text === "tournament_hard_reload");
  if (!hardReload || hardReload.index <= softLinkIndex) return "anonymous_tournament_hard_reload_order";
  const hydrationChecks = anonymousStatements.slice(previousNavigation.index + 1, softLinkDrain[0].index)
    .filter((statement) => {
      if (!typescript.isExpressionStatement(statement) || !typescript.isAwaitExpression(statement.expression)) return false;
      const matcher = unwrap(statement.expression.expression);
      if (!typescript.isCallExpression(matcher) || !typescript.isPropertyAccessExpression(matcher.expression)
        || matcher.expression.name.text !== "toHaveCount" || matcher.arguments.length !== 1
        || !typescript.isNumericLiteral(matcher.arguments[0]) || matcher.arguments[0].text !== "1") return false;
      const assertion = callNamed(matcher.expression.expression, "expect");
      if (assertion?.arguments.length !== 1) return false;
      const locator = unwrap(assertion.arguments[0]);
      return typescript.isCallExpression(locator) && typescript.isPropertyAccessExpression(locator.expression)
        && locator.expression.name.text === "locator" && isIdentifier(locator.expression.expression, "page")
        && locator.arguments.length === 1 && typescript.isStringLiteral(locator.arguments[0])
        && locator.arguments[0].text === homeHydrationMarker;
    });
  if (hydrationChecks.length !== 1) return "anonymous_tournament_link_hydration_missing";
  const preActivationHealthChecks = nestedCalls(anonymousStatements, "assertCandidateTournamentListRscHealthy")
    .filter(({ call, index }) => index > softLinkDrain[0].index
      && index < softLinkIndex
      && typescript.isExpressionStatement(call.parent)
      && call.parent.expression === call);
  if (preActivationHealthChecks.length !== 1) {
    return "anonymous_tournament_link_rsc_health_before_activation_missing";
  }
  const linkSteps = softLinkCallback.body.statements;
  const focusIndex = linkSteps.indexOf(awaitedTournamentLinkFocus.parent.parent);
  const enterIndex = linkSteps.indexOf(awaitedEnterActivation.parent.parent);
  const focusedPageDrains = directCalls(linkSteps, "settleCandidatePendingRscFetchesBeforeNavigation");
  if (focusIndex < 0 || focusedPageDrains.length !== 1
    || !isPageTrue(focusedPageDrains[0].call, "tournament_list_navigation")
    || focusedPageDrains[0].index <= focusIndex
    || focusedPageDrains[0].index >= enterIndex
    || hasPriorTermination(linkSteps, enterIndex)) {
    return "anonymous_tournament_link_focused_page_drain_missing";
  }
  const checksLinkFocus = (statement) => {
    if (!typescript.isExpressionStatement(statement) || !typescript.isAwaitExpression(statement.expression)) return false;
    const matcher = unwrap(statement.expression.expression);
    if (!typescript.isCallExpression(matcher) || !typescript.isPropertyAccessExpression(matcher.expression)
      || matcher.expression.name.text !== "toBeFocused") return false;
    const assertion = callNamed(matcher.expression.expression, "expect");
    return assertion?.arguments.length === 1 && isIdentifier(unwrap(assertion.arguments[0]), "tournamentNavigationLink");
  };
  if (!checksLinkFocus(linkSteps[focusIndex + 1]) || !checksLinkFocus(linkSteps[enterIndex - 1])) {
    return "anonymous_tournament_link_focus_recheck_missing";
  }
  const viewportStep = linkSteps[focusIndex + 2];
  if (focusIndex + 2 >= focusedPageDrains[0].index
    || viewportStep?.getText(parsed) !== "await expect(tournamentNavigationLink).toBeInViewport();") {
    return "anonymous_tournament_link_viewport_missing";
  }
  const callbackDrain = directCalls(linkSteps, "settleCandidateContextRscFetchesBeforeNavigation")
    .filter(({ call }) => call.arguments.length === 2
      && isIdentifier(unwrap(call.arguments[0]), "anonymous")
      && typescript.isStringLiteral(unwrap(call.arguments[1]))
      && unwrap(call.arguments[1]).text === "tournament_list_navigation");
  if (callbackDrain.length !== 1) return "anonymous_tournament_link_click_drain_missing";
  if (!awaitedEnterActivation || callbackDrain[0].call.getStart() <= awaitedEnterActivation.getStart()) {
    return "anonymous_tournament_link_click_drain_order";
  }
  const hasHealthCheckAfter = (index) => {
    const step = linkSteps[index + 1];
    const check = step && typescript.isExpressionStatement(step)
      && callNamed(step.expression, "assertCandidateTournamentListRscHealthy");
    return check && check.arguments.length === 1 && isIdentifier(unwrap(check.arguments[0]), "evidence");
  };
  if (!hasHealthCheckAfter(focusedPageDrains[0].index)
    || !hasHealthCheckAfter(enterIndex) || !hasHealthCheckAfter(callbackDrain[0].index)) {
    return "anonymous_tournament_link_rsc_health_checks_missing";
  }
  const healthyChecks = nestedCalls(anonymousStatements, "assertCandidateTournamentListRscHealthy");
  if (healthyChecks.length < 10) return "anonymous_tournament_link_rsc_health_checks_missing";
  const pageCloses = directCalls(anonymousStatements, "withCandidatePageDeparture").filter(({ call }) => (
    call.arguments.length >= 3
    && typescript.isStringLiteral(unwrap(call.arguments[1]))
    && unwrap(call.arguments[1]).text === "page_close"
    && typescript.isArrowFunction(unwrap(call.arguments[2]))
    && navigationCalls(unwrap(call.arguments[2]).body).length === 0
  ));
  if (pageCloses.length !== 4) return "anonymous_tournament_page_close_missing";
  const bracketClose = pageCloses.find(({ call }) => isIdentifier(unwrap(call.arguments[0]), "bracketPage"));
  const homeReset = anonymousNavigations.find(({ call }) => unwrap(call.arguments[1]).text === "home_reset_navigation");
  if (!bracketClose || !homeReset || bracketClose.index >= homeReset.index
    || anonymousStatements[homeReset.index - 1]?.getText(parsed) !== "await page.bringToFront();"
    || !anonymousStatements.slice(homeReset.index + 1, softLinkDrain[0].index).some((step) => (
      step.getText(parsed) === 'await expect.poll(() => page.evaluate(() => document.visibilityState)).toBe("visible");'
    ))) {
    return "anonymous_tournament_home_page_not_foreground";
  }
  const pageCloseDrains = directCalls(anonymousStatements, "settleCandidatePendingRscFetchesBeforeNavigation");
  for (const { call: closeCall, index: closeIndex } of pageCloses) {
    const closedPageName = unwrap(closeCall.arguments[0]);
    if (!typescript.isIdentifier(closedPageName)) return "anonymous_tournament_page_close_binding";
    const hasMatchingDrain = pageCloseDrains.some(({ call: drainCall, index: drainIndex }) => (
      drainIndex < closeIndex
      && drainCall.arguments.length === 3
      && isIdentifier(unwrap(drainCall.arguments[0]), closedPageName.text)
      && unwrap(drainCall.arguments[1]).kind === typescript.SyntaxKind.TrueKeyword
      && typescript.isStringLiteral(unwrap(drainCall.arguments[2]))
      && unwrap(drainCall.arguments[2]).text === "tournament_list_navigation"
    ));
    if (!hasMatchingDrain) return "anonymous_tournament_page_close_drain_missing";
  }
  const contextCloseStatement = anonymousStatements.find((statement) => (
    statement.getText(parsed).includes("await anonymous.close()")
  ));
  if (!contextCloseStatement
    || !healthyChecks.some(({ call }) => call.getStart() > contextCloseStatement.getStart())) {
    return "anonymous_tournament_rsc_health_after_context_close_missing";
  }
  const contextDrainHelper = parsed.statements.find((statement) => (
    typescript.isFunctionDeclaration(statement)
    && statement.name?.text === "settleCandidateContextRscFetchesBeforeNavigation"
    && statement.body
  ));
  const contextDrainSource = contextDrainHelper?.getText(parsed) ?? "";
  if (!contextDrainHelper
    || !/for\s*\(const activePage of context\.pages\(\)\)/u.test(contextDrainSource)
    || !/if\s*\(activePage\.isClosed\(\)\)\s*continue/u.test(contextDrainSource)
    || !/await settleCandidatePendingRscFetchesBeforeNavigation\(activePage, true, checkpoint\)/u.test(contextDrainSource)) {
    return "anonymous_tournament_context_drain_incomplete";
  }
  const softLinkSource = softLinkCallback.body.getText(parsed);
  if (!/expect\(page\)\.toHaveURL\(\/\\\/tournaments\$\/u\)/u.test(softLinkSource)
    || !linkSteps.slice(enterIndex + 1, callbackDrain[0].index).some((step) => (
      step.getText(parsed) === 'await expect(tournamentNavigationLink).toContainClass("nav-link-active");'
    ))
    || !/expect\(card\)\.toBeVisible\(\)/u.test(softLinkSource)
    || !/item\.naturalWidth\s*>\s*0/u.test(softLinkSource)
    || softLinkSource.indexOf("settleCandidateContextRscFetchesBeforeNavigation")
      <= softLinkSource.indexOf("item.naturalWidth")) {
    return "anonymous_tournament_link_destination_checks_missing";
  }
  const anonymousNavigationFailure = navigationScopeFailure(
    anonymousStatements,
    "anonymous_test",
    softLink,
  );
  if (anonymousNavigationFailure) return anonymousNavigationFailure;
  return null;
}

const navigationDrainFixture = `
async function expectRenderedPublicPatch(page: Page, patch: PublicPatch): Promise<void> {
  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");
  await withCandidatePageDeparture(page, "navigation", () => page.goto("/patches/fixed"));
}
async function withCandidatePublicPageNavigation<T>(
  page: Page,
  checkpoint: string,
  perform: () => Promise<T>,
  prepare?: () => Promise<void>,
): Promise<T> {
  await prepare?.();
  const result = await withCandidatePageDeparture(page, "navigation", perform, checkpoint);
  return result;
}
async function settleCandidateContextRscFetchesBeforeNavigation(
  context: BrowserContext,
  checkpoint: CandidateRscDrainCheckpoint,
): Promise<void> {
  for (const activePage of context.pages()) {
    if (activePage.isClosed()) continue;
    await settleCandidatePendingRscFetchesBeforeNavigation(activePage, true, checkpoint);
  }
}
test("candidate:public-content-rendering", async ({ page }) => {
  for (const detail of details) {
    await expectRenderedPublicPatch(page, detail);
  }
  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");
  const patchDocumentResponse = await withCandidatePageDeparture(page, "navigation", () => page.goto("/public"));
});
test("candidate:anonymous-public-routes", async ({ page }) => {
  const mobilePage = page;
  const bracketPage = page;
  await withCandidatePublicPageNavigation(page, "home_mobile_navigation", () => page.goto("/"));
  await withCandidatePublicPageNavigation(page, "home_desktop_navigation", () => page.goto("/"));
  await withCandidatePublicPageNavigation(page, "tournament_list_navigation", () => page.goto("/tournaments"), () => settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_list_navigation"));
  await withCandidatePublicPageNavigation(page, "tournament_detail_navigation", () => page.goto("/tournaments/fixture"), () => settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_detail_navigation"));
  await withCandidatePublicPageNavigation(bracketPage, "bracket_navigation", () => bracketPage.goto("/bracket"));
  await settleCandidatePendingRscFetchesBeforeNavigation(bracketPage, true, "tournament_list_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await withCandidatePageDeparture(bracketPage, "page_close", () => bracketPage.close(), "bracket_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await page.bringToFront();
  await withCandidatePublicPageNavigation(page, "home_reset_navigation", () => page.goto("/"), () => settleCandidatePendingRscFetchesBeforeNavigation(page, true, "home_reset_navigation"));
  ${homeHydrationCheck}
  await expect.poll(() => page.evaluate(() => document.visibilityState)).toBe("visible");
  const tournamentNavigationLink = page.locator('header.site-header nav a[href="/tournaments"]');
  await expect(tournamentNavigationLink).toHaveCount(1);
  await expect(tournamentNavigationLink).toBeVisible();
  assertCandidateTournamentListRscHealthy(evidence);
  await settleCandidateContextRscFetchesBeforeNavigation(anonymous, "tournament_list_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await withCandidatePublicPageNavigation(page, "tournament_link_click", async () => {
    await tournamentNavigationLink.focus();
    await expect(tournamentNavigationLink).toBeFocused();
    await expect(tournamentNavigationLink).toBeInViewport();
    await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_list_navigation");
    assertCandidateTournamentListRscHealthy(evidence);
    await expect(tournamentNavigationLink).toBeFocused();
    await page.keyboard.press("Enter");
    assertCandidateTournamentListRscHealthy(evidence);
    await expect(page).toHaveURL(/\\/tournaments$/u);
    await expect(tournamentNavigationLink).toContainClass("nav-link-active");
    await expect(card).toBeVisible();
    await expect.poll(async () => card.evaluate((node) => [...node.querySelectorAll("img")].every((item) => item.complete && item.naturalWidth > 0))).toBe(true);
    await settleCandidateContextRscFetchesBeforeNavigation(anonymous, "tournament_list_navigation");
    assertCandidateTournamentListRscHealthy(evidence);
  });
  assertCandidateTournamentListRscHealthy(evidence);
  const hardReload = await withCandidatePublicPageNavigation(page, "tournament_hard_reload", () => page.reload(), () => settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_hard_reload"));
  try {
    await withCandidatePublicPageNavigation(createdAdminPage, "admin_navigation", () => createdAdminPage.goto("/admin"));
  } catch {
    throw new Error("fixture navigation failure");
  }
  await settleCandidatePendingRscFetchesBeforeNavigation(createdAdminPage, true, "tournament_list_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await withCandidatePageDeparture(createdAdminPage, "page_close", () => createdAdminPage.close(), "admin_navigation");
  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_list_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await withCandidatePageDeparture(page, "page_close", () => page.close(), "tournament_hard_reload");
  assertCandidateTournamentListRscHealthy(evidence);
  await settleCandidatePendingRscFetchesBeforeNavigation(mobilePage, true, "tournament_list_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await withCandidatePageDeparture(mobilePage, "page_close", () => mobilePage.close(), "home_mobile_navigation");
  assertCandidateTournamentListRscHealthy(evidence);
  await anonymous.close();
  assertCandidateTournamentListRscHealthy(evidence);
});
`;
const replacePublicTestBody = (source, before, after) => {
  const marker = 'test("candidate:public-content-rendering"';
  const testStart = source.indexOf(marker);
  const target = source.indexOf(before, testStart);
  assert.ok(testStart >= 0 && target >= 0, "public navigation fixture mutation target exists");
  return `${source.slice(0, target)}${after}${source.slice(target + before.length)}`;
};
const replaceAnonymousTestBody = (source, before, after) => {
  const marker = 'test("candidate:anonymous-public-routes"';
  const testStart = source.indexOf(marker);
  const target = source.indexOf(before, testStart);
  assert.ok(testStart >= 0 && target >= 0, "anonymous navigation fixture mutation target exists");
  return `${source.slice(0, target)}${after}${source.slice(target + before.length)}`;
};
assert.equal(candidateNavigationDrainContractFailure(navigationDrainFixture), null);
for (const replacement of [
  "",
  homeHydrationCheck.replace("await ", ""),
  homeHydrationCheck.replace("page.locator", "mobilePage.locator"),
  homeHydrationCheck.replace(homeHydrationMarker, "header.site-header"),
  homeHydrationCheck.replace("toHaveCount(1)", "toHaveCount(0)"),
  `if (false) { ${homeHydrationCheck} }`,
]) {
  assert.equal(
    candidateNavigationDrainContractFailure(replaceAnonymousTestBody(navigationDrainFixture, homeHydrationCheck, replacement)),
    "anonymous_tournament_link_hydration_missing",
  );
}
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    replaceAnonymousTestBody(navigationDrainFixture, homeHydrationCheck, ""),
    'await withCandidatePublicPageNavigation(page, "tournament_link_click"',
    `${homeHydrationCheck}\n  await withCandidatePublicPageNavigation(page, "tournament_link_click"`,
  )),
  "anonymous_tournament_link_hydration_missing",
  "the client-only marker must precede the context drain",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    '  await expect(tournamentNavigationLink).toBeVisible();',
    '  await expect(tournamentNavigationLink).toHaveCount(1);',
  )),
  "anonymous_tournament_link_not_visible",
  "the keyboard transition is bound to the visible tournament link",
);
assert.equal(
  candidateNavigationDrainContractFailure(replacePublicTestBody(
    navigationDrainFixture,
    '  const patchDocumentResponse = await withCandidatePageDeparture(page, "navigation", () => page.goto("/public"));',
    '  await withCandidatePageDeparture(page, "navigation", () => page.goto("/extra"));\n  const patchDocumentResponse = await withCandidatePageDeparture(page, "navigation", () => page.goto("/public"));',
  )),
  "public_test_navigation_missing_or_ambiguous",
);
assert.equal(
  candidateNavigationDrainContractFailure(replacePublicTestBody(
    navigationDrainFixture,
    '  const patchDocumentResponse = await withCandidatePageDeparture(page, "navigation", () => page.goto("/public"));',
    '  const patchDocumentResponse = await withCandidatePageDeparture(page, "navigation", () => { void page.goto("/extra"); return page.goto("/public"); });',
  )),
  "public_test_navigation_callback_missing",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    "\n});",
    '\n  await withCandidatePublicPageNavigation(page, "unexpected_checkpoint", () => page.goto("/unexpected"));\n});',
  )),
  "anonymous_navigation_checkpoint_set",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    '  await withCandidatePublicPageNavigation(page, "tournament_link_click"',
    '  await withCandidatePageDeparture(page, "navigation", () => page.goto("/extra"));\n  await withCandidatePublicPageNavigation(page, "tournament_link_click"',
  )),
  "anonymous_unlisted_page_departure",
);
const anonymousHardReloadCall = 'const hardReload = await withCandidatePublicPageNavigation(page, "tournament_hard_reload", () => page.reload(), () => settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_hard_reload"));';
assert.equal(candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
  replaceAnonymousTestBody(navigationDrainFixture, anonymousHardReloadCall, ""),
  homeHydrationCheck,
  `${anonymousHardReloadCall}\n  ${homeHydrationCheck}`,
)), "anonymous_tournament_hard_reload_order");
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    anonymousHardReloadCall,
    anonymousHardReloadCall.replace(", () => settleCandidatePendingRscFetchesBeforeNavigation(page, true, \"tournament_hard_reload\")", ""),
  )),
  "anonymous_tournament_hard_reload_drain_missing",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    anonymousHardReloadCall,
    anonymousHardReloadCall.replace(
      'settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_hard_reload")',
      'settleCandidatePendingRscFetchesBeforeNavigation(page, false, "tournament_hard_reload")',
    ),
  )),
  "anonymous_tournament_hard_reload_drain_arguments",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    anonymousHardReloadCall,
    anonymousHardReloadCall.replace('"tournament_hard_reload"', '"unexpected_checkpoint"'),
  )),
  "anonymous_navigation_checkpoint_set",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    anonymousHardReloadCall,
    anonymousHardReloadCall.replace("() => page.reload()", "() => Promise.resolve()"),
  )),
  "anonymous_tournament_hard_reload_navigation_callback",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    anonymousHardReloadCall,
    anonymousHardReloadCall.replace(
      'withCandidatePublicPageNavigation(page, "tournament_hard_reload"',
      'withCandidatePublicPageNavigation(mobilePage, "tournament_hard_reload"',
    ),
  )),
  "anonymous_tournament_hard_reload_page_binding",
);
const commentOnlyHardReloadDrain = replaceAnonymousTestBody(
  navigationDrainFixture,
  anonymousHardReloadCall,
  anonymousHardReloadCall.replace(
    '() => settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_hard_reload")',
    '() => { /* settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_hard_reload") */ }',
  ),
);
assert.equal(
  candidateNavigationDrainContractFailure(commentOnlyHardReloadDrain),
  "anonymous_tournament_hard_reload_drain_missing",
);
const wrapperPrepareAfterNavigation = navigationDrainFixture.replace(
  '  await prepare?.();\n  const result = await withCandidatePageDeparture(page, "navigation", perform, checkpoint);',
  '  const result = await withCandidatePageDeparture(page, "navigation", perform, checkpoint);\n  await prepare?.();',
);
assert.equal(
  candidateNavigationDrainContractFailure(wrapperPrepareAfterNavigation),
  "navigation_wrapper_prepare_order",
);
assert.equal(
  candidateNavigationDrainContractFailure(navigationDrainFixture.replace(
    'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  await withCandidatePageDeparture(page, "navigation"',
    'await withCandidatePageDeparture(page, "navigation"',
  )),
  "helper_drain_missing_or_ambiguous",
);
assert.equal(
  candidateNavigationDrainContractFailure(navigationDrainFixture.replace(
    'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");',
    'await settleCandidatePendingRscFetchesBeforeNavigation(page, false, "public_content_detail_navigation");',
  )),
  "helper_drain_arguments",
);
const helperDrainAfterNavigation = navigationDrainFixture.replace(
  'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  await withCandidatePageDeparture(page, "navigation", () => page.goto("/patches/fixed"));',
  'await withCandidatePageDeparture(page, "navigation", () => page.goto("/patches/fixed"));\n  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");',
);
assert.equal(candidateNavigationDrainContractFailure(helperDrainAfterNavigation), "helper_drain_order");
assert.equal(
  candidateNavigationDrainContractFailure(navigationDrainFixture.replace(
    'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  await withCandidatePageDeparture',
    'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  return;\n  await withCandidatePageDeparture',
  )),
  "helper_drain_order",
);
const helperNoopNavigation = navigationDrainFixture.replace(
  '() => page.goto("/patches/fixed")',
  "() => Promise.resolve()",
);
assert.equal(
  candidateNavigationDrainContractFailure(helperNoopNavigation),
  "helper_navigation_callback_missing",
);
const publicNavigationNoop = replacePublicTestBody(
  navigationDrainFixture,
  'const patchDocumentResponse = await withCandidatePageDeparture(page, "navigation", () => page.goto("/public"));',
  'const patchDocumentResponse = await withCandidatePageDeparture(page, "navigation", () => Promise.resolve());',
);
assert.equal(
  candidateNavigationDrainContractFailure(publicNavigationNoop),
  "public_test_navigation_callback_missing",
);
const publicNavigationUnwrapped = replacePublicTestBody(
  navigationDrainFixture,
  'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  const patchDocumentResponse',
  'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  await page.goto("/unwrapped");\n  const patchDocumentResponse',
);
assert.equal(
  candidateNavigationDrainContractFailure(publicNavigationUnwrapped),
  "public_test_navigation_unwrapped",
);
assert.equal(
  candidateNavigationDrainContractFailure(replacePublicTestBody(
    navigationDrainFixture,
    'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  const patchDocumentResponse',
    'await settleCandidatePendingRscFetchesBeforeNavigation(page, false, "public_content_detail_navigation");\n  const patchDocumentResponse',
  )),
  "public_test_drain_arguments",
);
assert.equal(
  candidateNavigationDrainContractFailure(replacePublicTestBody(
    navigationDrainFixture,
    'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  const patchDocumentResponse = await withCandidatePageDeparture(page, "navigation", () => page.goto("/public"));',
    'const patchDocumentResponse = await withCandidatePageDeparture(page, "navigation", () => page.goto("/public"));\n  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");',
  )),
  "public_test_drain_order",
);
assert.equal(
  candidateNavigationDrainContractFailure(replacePublicTestBody(
    navigationDrainFixture,
    'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  const patchDocumentResponse',
    'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  return;\n  const patchDocumentResponse',
  )),
  "public_test_drain_order",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    '  await withCandidatePublicPageNavigation(page, "tournament_link_click"',
    '  return;\n  await withCandidatePublicPageNavigation(page, "tournament_link_click"',
  )),
  "anonymous_tournament_link_click_unreachable",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    'await page.keyboard.press("Enter");',
    'await tournamentNavigationLink.click();',
  )),
  "anonymous_tournament_link_click_callback",
  "pointer activation cannot replace keyboard activation of the visible link",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    'await page.keyboard.press("Enter");',
    'await page.keyboard.press("Space");',
  )),
  "anonymous_tournament_link_click_callback",
  "the visible link is activated with Enter after focus",
);
const focusedPageDrain = 'await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "tournament_list_navigation");';
const focusedViewportCheck = "await expect(tournamentNavigationLink).toBeInViewport();";
for (const [step, failure] of [
  ["await page.bringToFront();", "anonymous_tournament_home_page_not_foreground"],
  ['await expect.poll(() => page.evaluate(() => document.visibilityState)).toBe("visible");', "anonymous_tournament_home_page_not_foreground"],
  [focusedViewportCheck, "anonymous_tournament_link_viewport_missing"],
  ['await expect(tournamentNavigationLink).toContainClass("nav-link-active");', "anonymous_tournament_link_destination_checks_missing"],
]) {
  for (const replacement of ["", step.replace("await ", ""), step.replace(/page|tournamentNavigationLink/u, "mobilePage"), `if (false) { ${step} }`]) {
    assert.equal(candidateNavigationDrainContractFailure(
      replaceAnonymousTestBody(navigationDrainFixture, step, replacement),
    ), failure);
  }
}
assert.equal(candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
  replaceAnonymousTestBody(navigationDrainFixture, focusedViewportCheck, ""),
  focusedPageDrain,
  `${focusedPageDrain} ${focusedViewportCheck}`,
)), "anonymous_tournament_link_viewport_missing");
for (const replacement of [
  "",
  focusedPageDrain.replace("await ", ""),
  focusedPageDrain.replace("(page,", "(mobilePage,"),
  focusedPageDrain.replace("true", "false"),
  focusedPageDrain.replace("tournament_list_navigation", "tournament_detail_navigation"),
  `if (false) { ${focusedPageDrain} }`,
  `return; ${focusedPageDrain}`,
]) {
  assert.equal(
    candidateNavigationDrainContractFailure(replaceAnonymousTestBody(navigationDrainFixture, focusedPageDrain, replacement)),
    "anonymous_tournament_link_focused_page_drain_missing",
  );
}
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    replaceAnonymousTestBody(navigationDrainFixture, focusedPageDrain, ""),
    'await page.keyboard.press("Enter");',
    `await page.keyboard.press("Enter"); ${focusedPageDrain}`,
  )),
  "anonymous_tournament_link_focused_page_drain_missing",
  "a late drain cannot protect keyboard activation",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    'await expect(tournamentNavigationLink).toBeFocused();\n    await page.keyboard.press("Enter");',
    'await page.keyboard.press("Enter");',
  )),
  "anonymous_tournament_link_focus_recheck_missing",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    `${focusedPageDrain}\n    assertCandidateTournamentListRscHealthy(evidence);`,
    focusedPageDrain,
  )),
  "anonymous_tournament_link_rsc_health_checks_missing",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    '  await settleCandidateContextRscFetchesBeforeNavigation(anonymous, "tournament_list_navigation");\n  assertCandidateTournamentListRscHealthy(evidence);\n  await withCandidatePublicPageNavigation(page, "tournament_link_click"',
    '  assertCandidateTournamentListRscHealthy(evidence);\n  await withCandidatePublicPageNavigation(page, "tournament_link_click"',
  )),
  "anonymous_tournament_link_click_prepare_missing",
  "pending foreground/background RSC is drained before the keyboard transition",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    '  await settleCandidateContextRscFetchesBeforeNavigation(anonymous, "tournament_list_navigation");\n  assertCandidateTournamentListRscHealthy(evidence);\n  await withCandidatePublicPageNavigation(page, "tournament_link_click"',
    '  await settleCandidateContextRscFetchesBeforeNavigation(anonymous, "tournament_list_navigation");\n  await withCandidatePublicPageNavigation(page, "tournament_link_click"',
  )),
  "anonymous_tournament_link_rsc_health_before_activation_missing",
  "the exact-route failure counter is checked after pre-drain and before activation",
);
assert.equal(
  candidateNavigationDrainContractFailure(replaceAnonymousTestBody(
    navigationDrainFixture,
    'await settleCandidateContextRscFetchesBeforeNavigation(anonymous, "tournament_list_navigation");\n    assertCandidateTournamentListRscHealthy(evidence);',
    'assertCandidateTournamentListRscHealthy(evidence);',
  )),
  "anonymous_tournament_link_click_drain_missing",
  "post-transition RSC requests reach a normal terminal before the route check completes",
);
for (const invalidFixture of [
  navigationDrainFixture.replace('await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");', '// await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");'),
  navigationDrainFixture.replace('await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");', 'const claim = "await settleCandidatePendingRscFetchesBeforeNavigation(page, true, \\"public_content_detail_navigation\\");";'),
  navigationDrainFixture.replace(
    '  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  const patchDocumentResponse',
    '  function nested() { await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation"); }\n  const patchDocumentResponse',
  ),
  navigationDrainFixture.replace('settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation")', 'settleCandidatePendingRscFetchesBeforeNavigation(page, false, "public_content_detail_navigation")'),
  navigationDrainFixture.replace('test("candidate:public-content-rendering"', 'test("candidate:another-test"'),
  navigationDrainFixture.replace(
    '  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  const patchDocumentResponse',
    '  return;\n  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  const patchDocumentResponse',
  ),
  navigationDrainFixture.replace(
    '  await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation");\n  const patchDocumentResponse',
    '  if (false) { await settleCandidatePendingRscFetchesBeforeNavigation(page, true, "public_content_detail_navigation"); }\n  const patchDocumentResponse',
  ),
]) {
  assert.notEqual(candidateNavigationDrainContractFailure(invalidFixture), null);
}
assert.equal(
  candidateNavigationDrainContractFailure(candidateAcceptanceSource),
  null,
  "candidate navigation drain call sites retain their ordered, in-scope contract",
);
function loadCandidateAcceptanceFunction(name, nextFunctionName) {
  const start = candidateAcceptanceSource.indexOf(`function ${name}(`);
  const end = candidateAcceptanceSource.indexOf(`\nfunction ${nextFunctionName}(`, start);
  assert.ok(start >= 0 && end > start, `candidate source function ${name} is present`);
  const compiled = typescript.transpileModule(candidateAcceptanceSource.slice(start, end), {
    compilerOptions: { target: typescript.ScriptTarget.ES2022 },
  }).outputText;
  return new Function(`${compiled}; return ${name};`)();
}
const navigationWrapperStart = candidateAcceptanceSource.indexOf("async function withCandidatePublicPageNavigation");
const navigationWrapperEnd = candidateAcceptanceSource.indexOf("\nfunction isCandidateRouteRscFetch", navigationWrapperStart);
assert.ok(navigationWrapperStart >= 0 && navigationWrapperEnd > navigationWrapperStart);
const navigationWrapperSource = candidateAcceptanceSource.slice(navigationWrapperStart, navigationWrapperEnd);
assert.ok(navigationWrapperSource.indexOf("await prepare?.();") < navigationWrapperSource.indexOf("withCandidatePageDeparture"));
const rscFetchHelperStart = candidateAcceptanceSource.indexOf("function isCandidateRouteRscFetch");
const rscFetchHelperEnd = candidateAcceptanceSource.indexOf("\nasync function assertPolicy", rscFetchHelperStart);
assert.ok(rscFetchHelperStart >= 0 && rscFetchHelperEnd > rscFetchHelperStart);
const rscFetchHelperSource = candidateAcceptanceSource.slice(rscFetchHelperStart, rscFetchHelperEnd);
const pendingRscDrainStart = candidateAcceptanceSource.indexOf(
  "async function settleCandidatePendingRscFetchesBeforeNavigation(",
);
const pendingRscDrainEnd = candidateAcceptanceSource.indexOf(
  "\nfunction emitCandidateRscDrainDiagnostic",
  pendingRscDrainStart,
);
assert.ok(pendingRscDrainStart >= 0 && pendingRscDrainEnd > pendingRscDrainStart);
const pendingRscDrainSource = candidateAcceptanceSource.slice(pendingRscDrainStart, pendingRscDrainEnd);
const requestLedgerHelperStart = candidateAcceptanceSource.indexOf("function signalCandidateRequestLedgerChange(");
const requestLedgerHelperEnd = candidateAcceptanceSource.indexOf("\nfunction candidateRequestTargetRelation", requestLedgerHelperStart);
assert.ok(requestLedgerHelperStart >= 0 && requestLedgerHelperEnd > requestLedgerHelperStart);
const requestLedgerHelperSource = candidateAcceptanceSource.slice(requestLedgerHelperStart, requestLedgerHelperEnd);
const requestLedgerSignalEnd = candidateAcceptanceSource.indexOf("\nfunction waitForCandidateRequestLedgerChange", requestLedgerHelperStart);
assert.ok(requestLedgerSignalEnd > requestLedgerHelperStart);
const requestLedgerSignalSource = candidateAcceptanceSource.slice(requestLedgerHelperStart, requestLedgerSignalEnd);
assert.match(rscFetchHelperSource, /requestUrl\.origin === new URL\(origin\)\.origin/u);
assert.match(rscFetchHelperSource, /requestUrl\.pathname === pathname/u);
assert.match(rscFetchHelperSource, /request\.method\(\) === "GET"/u);
assert.match(rscFetchHelperSource, /request\.resourceType\(\) === "fetch"/u);
assert.match(rscFetchHelperSource, /request\.headers\(\)\.rsc === "1"/u);
assert.match(rscFetchHelperSource, /function recordCandidateTournamentListRscFailure/u);
assert.match(rscFetchHelperSource, /function assertCandidateTournamentListRscHealthy/u);
assert.match(rscFetchHelperSource, /tournamentListRscFailureEventCount >= 512/u);
assert.match(rscFetchHelperSource, /tournamentListRscFailuresTruncated/u);
assert.match(rscFetchHelperSource, /activeDrain\?\.pendingSnapshotRequests\?\.has\(request\)/u,
  "only an exact request already captured in its page-local strict snapshot gets the raw fatal rule");
assert.match(rscFetchHelperSource, /expectedCancellation && requestPage && !capturedInStrictDrain/u,
  "only a page-owned classified cancellation outside the strict snapshot is exempt");
assert.match(rscFetchHelperSource, /candidate-tournament-list-rsc-failure-diagnostic/u,
  "the direct route-health assertion emits a bounded closed diagnostic");
assert.match(
  candidateAcceptanceSource,
  /candidate-tournament-list-rsc-failure-diagnostic[\s\S]*?expected_cancellation_count/u,
  "the route-health producer uses the field names validated by the candidate reporter",
);
assert.match(candidateReporterSource, /TOURNAMENT_LIST_RSC_FAILURE_DIAGNOSTIC_PREFIX = "\[candidate-tournament-list-rsc-failure-diagnostic\] "/u,
  "the closed candidate reporter sanitizer consumes the route-health producer prefix");
assert.match(pendingRscDrainSource, /requestAnimationFrame\(\(\) => requestAnimationFrame/u);
assert.match(pendingRscDrainSource, /waitForCandidateRequestLedgerChange/u);
assert.match(pendingRscDrainSource, /const deadline = startedAt \+ 10_000/u);
assert.doesNotMatch(pendingRscDrainSource, /request\.response\(\)|response\.finished\(\)/u);
assert.match(requestLedgerHelperSource, /waiters\.add\(onChange\)/u);
assert.match(requestLedgerHelperSource, /if \(!shouldWait\(\)\) finish\(true\)/u);
const ledgerOnChangeSource = requestLedgerHelperSource.split("const onChange = (): void => {", 2)[1]?.split("\n    };", 1)[0] ?? "";
assert.match(ledgerOnChangeSource, /if \(!shouldWait\(\)\) finish\(true\)/u,
  "ledger signals only release a wait after the captured batch or a fatal guard changes");
assert.match(requestLedgerHelperSource, /for \(const resolve of \[\.\.\.waiters\]\) resolve\(\)/u);
assert.doesNotMatch(requestLedgerSignalSource, /requestLedgerWaitersByPage\.delete\(page\)/u);
assert.match(requestLedgerHelperSource, /signalCandidateRequestLedgerChange\(evidence, page\)/u);
const requestFinishedStart = candidateAcceptanceSource.indexOf('context.on("requestfinished", (request) => {');
const requestFinishedEnd = candidateAcceptanceSource.indexOf('\n  context.on("requestfailed"', requestFinishedStart);
assert.ok(requestFinishedStart >= 0 && requestFinishedEnd > requestFinishedStart);
assert.match(
  candidateAcceptanceSource.slice(requestFinishedStart, requestFinishedEnd),
  /finishCandidateRequestDiagnostic\(evidence, request\)/u,
);
assert.match(candidateAcceptanceSource, /context\.on\("requestfailed", \(request\) => \{/u);
const requestFailedStart = candidateAcceptanceSource.indexOf('context.on("requestfailed", (request) => {');
const requestFailedEnd = candidateAcceptanceSource.indexOf('\n  context.on("close"', requestFailedStart);
assert.ok(requestFailedStart >= 0 && requestFailedEnd > requestFailedStart);
const requestFailedSource = candidateAcceptanceSource.slice(requestFailedStart, requestFailedEnd);
assert.ok(requestFailedSource.indexOf("recordCandidateTournamentListRscFailure(evidence, request, expectedCancellation)")
  > requestFailedSource.indexOf("isExpectedCancellation("),
"the exact-route counter consumes the one-shot classified cancellation result");
assert.ok(requestFailedSource.indexOf("recordCandidateRscDrainRequestFailure(evidence, request)")
  < requestFailedSource.indexOf("isExpectedCancellation("),
"the old same-page pending-snapshot failure rule runs before optional-cancellation return");
assert.equal(
  (requestFailedSource.match(/isExpectedCancellation\(/gu) ?? []).length,
  1,
  "the request failure event consumes cancellation classification exactly once",
);
const expectedCancellationBranchStart = requestFailedSource.indexOf("if (expectedCancellation) {");
const expectedCancellationReturn = requestFailedSource.indexOf("return;", expectedCancellationBranchStart);
const strictPolicyFailureCall = requestFailedSource.indexOf("recordCandidateRequestFailure(", expectedCancellationReturn);
assert.ok(expectedCancellationBranchStart >= 0
  && expectedCancellationReturn > expectedCancellationBranchStart
  && strictPolicyFailureCall > expectedCancellationReturn,
"unexpected request failures still reach the global strict request policy after the one-shot cancellation return");
const requestTrackingStart = candidateAcceptanceSource.indexOf("function trackCandidateRequestDiagnosticStart(");
const requestTrackingEnd = candidateAcceptanceSource.indexOf("\nfunction finishCandidateRequestDiagnostic", requestTrackingStart);
assert.ok(requestTrackingStart >= 0 && requestTrackingEnd > requestTrackingStart);
const requestTrackingSource = candidateAcceptanceSource.slice(requestTrackingStart, requestTrackingEnd);
assert.match(requestTrackingSource, /else if \(metadata\.sameOriginRscFetch\) \{\n\s+evidence\.rscRequestLedgerOverflowByPage\.add\(page\)/u);
assert.doesNotMatch(requestTrackingSource, /pendingSnapshotRequests\.add/u,
  "new starts cannot be retroactively added to an already captured pending batch");
assert.match(candidateAcceptanceSource, /activeDrain\?\.pendingSnapshotRequests\.has\(request\)/u);
assert.match(pendingRscDrainSource, /observation\.pendingSnapshotRequests\.add\(request\)/u);
const readinessStart = pendingRscDrainSource.indexOf("stableReadinessFrames < 2");
const readinessEnd = pendingRscDrainSource.indexOf("observation.readinessFramesActive = false", readinessStart);
const firstStrictSnapshot = pendingRscDrainSource.indexOf("observation.pendingSnapshotRequests.add(request)");
assert.ok(readinessStart >= 0 && readinessEnd > readinessStart && firstStrictSnapshot > readinessEnd,
  "strict pending snapshots start only after the stable readiness window");
const readinessSource = pendingRscDrainSource.slice(readinessStart, readinessEnd);
assert.match(pendingRscDrainSource, /document\.readyState === "complete"/u);
assert.match(readinessSource, /rscRequestStartedDuringReadinessFrame/u);
assert.match(readinessSource, /abortIfUnsafe\("readiness_frames"\)/u);
assert.doesNotMatch(readinessSource, /pendingRscRequests\(\)\.length\s*===\s*0/u,
  "a live ledger is not required to be empty before the strict snapshot");
const requestStartTrackingStart = candidateAcceptanceSource.indexOf("function trackCandidateRequestDiagnosticStart(");
const requestStartTrackingEnd = candidateAcceptanceSource.indexOf("\nfunction finishCandidateRequestDiagnostic", requestStartTrackingStart);
const requestStartTrackingSource = candidateAcceptanceSource.slice(requestStartTrackingStart, requestStartTrackingEnd);
assert.match(requestStartTrackingSource, /activeDrain\.readinessFramesActive\) activeDrain\.rscRequestStartedDuringReadinessFrame = true/u);
assert.match(requestStartTrackingSource, /if \(activeDrain\.observedRequests\.size >= 512\) \{\n\s+evidence\.rscRequestLedgerOverflowByPage\.add\(page\)/u,
  "readiness start detection fails closed at the diagnostic cap");
assert.match(pendingRscDrainSource, /pending\.some\(\(request\) => evidence\.inFlightRequestsByPage\.get\(page\)\?\.has\(request\)\)/u);
assert.match(rscFetchHelperSource, /policyRequestFailureCount > failuresBefore/u);
assert.match(rscFetchHelperSource, /waitForStableBrowserFrames/u);
assert.match(rscFetchHelperSource, /stableEmptyFrames >= 2/u);
assert.match(candidateAcceptanceSource, /header\.site-header nav a\[href="\/tournaments"\]/u);
assert.match(candidateAcceptanceSource, /tournamentNavigationLink\.focus\(\)/u);
assert.match(candidateAcceptanceSource, /page\.keyboard\.press\("Enter"\)/u);
assert.match(candidateAcceptanceSource, /settleCandidatePendingRscFetchesBeforeNavigation\(page, true, "tournament_list_navigation"\)/u);
assert.doesNotMatch(candidateAcceptanceSource, /tournamentNavigationLink\.click\(\)|settleCandidateRouteRscFetchBeforeNavigation|link\.hover\(/u);
const saved = {
  mkdirSync: fs.mkdirSync,
  writeFileSync: fs.writeFileSync,
  renameSync: fs.renameSync,
  chmodSync: fs.chmodSync,
  stdoutWrite: process.stdout.write,
};
let reporterOutput = "";

function captureReport(results, runStatus = "passed", stdoutEvents = []) {
  let reportBytes = null;
  reporterOutput = "";
  fs.mkdirSync = () => undefined;
  fs.writeFileSync = (_file, bytes) => { reportBytes = String(bytes); };
  fs.renameSync = () => undefined;
  fs.chmodSync = () => undefined;
  process.stdout.write = (chunk) => {
    reporterOutput += Buffer.isBuffer(chunk) ? chunk.toString("utf8") : String(chunk);
    return true;
  };
  try {
    const reporter = new Reporter({
      outputFile: "/private/report.json",
      sourceSha: "a".repeat(40),
      runId: "123456789-1",
      releaseSlug: "release-a123456789abc",
      publicFixtureManifestSha256: "b".repeat(64),
      publicSourceId: "https://old-sparky.com/api/v1/content/patch-index",
      candidateSourceFile,
    });
    const consumedStdoutEvents = new Set();
    for (const result of results) {
      const [title, projectName] = result.title.split("@");
      const expectedStatus = result.expectedStatus ?? "passed";
      const expectedOutcome = result.caseOutcome ?? (result.status === expectedStatus ? "expected" : "unexpected");
      const test = {
        title,
        expectedStatus,
        outcome: () => expectedOutcome,
        parent: { project: () => ({ name: projectName }) },
      };
      stdoutEvents.forEach((event, index) => {
        if (event.title === result.title) {
          reporter.onStdOut(event.chunk, test);
          consumedStdoutEvents.add(index);
        }
      });
      reporter.onTestEnd(test, {
        status: result.status,
        expectedStatus,
        retry: result.retry ?? 0,
        errors: result.errors ?? [],
      });
    }
    stdoutEvents.forEach((event, index) => {
      if (consumedStdoutEvents.has(index)) return;
      const [title, projectName = "unknown"] = event.title.split("@");
      reporter.onStdOut(event.chunk, {
        title,
        parent: { project: () => ({ name: projectName }) },
      });
    });
    reporter.onEnd({ status: runStatus });
    assert.ok(reportBytes);
    return JSON.parse(reportBytes);
  } finally {
    fs.mkdirSync = saved.mkdirSync;
    fs.writeFileSync = saved.writeFileSync;
    fs.renameSync = saved.renameSync;
    fs.chmodSync = saved.chmodSync;
    process.stdout.write = saved.stdoutWrite;
  }
}

const allPassed = required.map((title) => ({ title, status: "passed" }));
const pass = captureReport(allPassed);
assert.equal(pass.status, "passed");
assert.deepEqual(pass.test_counts, { total: 10, passed: 10, failed: 0, skipped: 0, flaky: 0 });
assert.deepEqual(pass.journeys, required);
assert.match(pass.test_identity_sha256, /^[a-f0-9]{64}$/u);
assert.match(reporterOutput, /candidate-qa: PASSED total=10 passed=10 failed=0 skipped=0 flaky=0 unexpected_test_ids=false/u);

const unexpectedPass = captureReport(allPassed.map((result, index) => index === 0
  ? { ...result, expectedStatus: "failed", caseOutcome: "unexpected" }
  : result));
assert.equal(unexpectedPass.status, "failed");
assert.deepEqual(unexpectedPass.test_counts, { total: 10, passed: 9, failed: 1, skipped: 0, flaky: 0 });
assert.match(reporterOutput, /journey=candidate:artifact-identity@desktop-chromium stage=test_execution family=other/u);

const missing = captureReport(allPassed.slice(1));
assert.equal(missing.status, "failed");
assert.match(reporterOutput, /journey=candidate:artifact-identity@desktop-chromium stage=test_discovery family=config/u);
assert.match(reporterOutput,
  /journey=candidate:artifact-identity@desktop-chromium stage=test_discovery family=config status=missing error_count=0 error_count_truncated=false error_class=unavailable reason=no_error_detail/u);
assert.match(reporterOutput, /unexpected_test_ids=false/u);
const failed = captureReport(allPassed.map((result, index) => index === 2 ? { ...result, status: "failed" } : result));
assert.equal(failed.status, "failed");
const skipped = captureReport(allPassed.map((result, index) => index === 1 ? { ...result, status: "skipped" } : result));
assert.equal(skipped.status, "failed");
assert.equal(skipped.test_counts.skipped, 1);
assert.match(reporterOutput,
  /stage=test_discovery family=config status=skipped error_count=0 error_count_truncated=false error_class=unavailable reason=no_error_detail/u);
const flaky = captureReport(allPassed.map((result, index) => index === 0
  ? { ...result, retry: 1, caseOutcome: "flaky" }
  : result));
assert.equal(flaky.status, "failed");
assert.equal(flaky.test_counts.flaky, 1);
const incompleteRun = captureReport(allPassed, "failed");
assert.equal(incompleteRun.status, "failed");

const authDiagnosticPrefix = "[candidate-auth-diagnostic] ";
const authDiagnosticPayload = (overrides = {}) => ({
  project: "desktop-chromium",
  session_cookie_present_before_get: false,
  session_status: 200,
  session_status_bucket: "2xx",
  explicit_cookie_control_status: 403,
  explicit_cookie_control_status_bucket: "4xx",
  ...overrides,
});
const authDiagnosticLine = (payload = authDiagnosticPayload()) => `${authDiagnosticPrefix}${JSON.stringify(payload)}\n`;
const authTestTitle = required[0];
const validAuthLine = authDiagnosticLine();
const authDiagnosticEvents = [
  {
    title: authTestTitle,
    chunk: `${authDiagnosticPrefix}{"project":"desktop-chromium","access_token":"private-auth-token-marker"}\n`,
  },
  { title: authTestTitle, chunk: "unrelated worker output cookie=private-worker-token-marker\n" },
  { title: authTestTitle, chunk: authDiagnosticLine(authDiagnosticPayload({ session_status_bucket: "5xx" })) },
  { title: "private-extra-title@private-project", chunk: validAuthLine },
  {
    title: authTestTitle,
    chunk: authDiagnosticLine(authDiagnosticPayload({ project: "iphone-13-webkit" })),
  },
  {
    title: authTestTitle,
    chunk: `${authDiagnosticPrefix}${JSON.stringify(authDiagnosticPayload())}${" ".repeat(800)}`,
  },
  { title: authTestTitle, chunk: `\n${validAuthLine.slice(0, 19)}` },
  { title: authTestTitle, chunk: Buffer.from(validAuthLine.slice(19)) },
  { title: authTestTitle, chunk: authDiagnosticLine(authDiagnosticPayload({
    session_cookie_present_before_get: true,
    session_status: 503,
    session_status_bucket: "5xx",
    explicit_cookie_control_status: "unavailable",
    explicit_cookie_control_status_bucket: "unavailable",
  })) },
  {
    title: required[1],
    chunk: authDiagnosticLine(authDiagnosticPayload({
      session_status: "invalid",
      session_status_bucket: "other",
      explicit_cookie_control_status: "unavailable",
      explicit_cookie_control_status_bucket: "unavailable",
    })),
  },
];
const authDiagnosticReport = captureReport(allPassed, "passed", authDiagnosticEvents);
assert.equal(authDiagnosticReport.status, "passed");
assert.equal((reporterOutput.match(/\[candidate-auth-diagnostic-safe\]/gu) ?? []).length, 2);
assert.ok(reporterOutput.includes(
  "[candidate-auth-diagnostic-safe] journey=candidate:artifact-identity@desktop-chromium project=desktop-chromium session_cookie_present_before_get=false session_status=200 session_status_bucket=2xx explicit_cookie_control_status=403 explicit_cookie_control_status_bucket=4xx\n",
));
assert.ok(reporterOutput.includes(
  "[candidate-auth-diagnostic-safe] journey=candidate:anonymous-public-routes@desktop-chromium project=desktop-chromium session_cookie_present_before_get=false session_status=invalid session_status_bucket=other explicit_cookie_control_status=unavailable explicit_cookie_control_status_bucket=unavailable\n",
));
assert.doesNotMatch(reporterOutput, /candidate-auth-diagnostic\]|private-auth-token-marker|private-worker-token-marker|access_token|cookie=/u);
assert.doesNotMatch(JSON.stringify(authDiagnosticReport), /private-auth-token-marker|private-worker-token-marker|access_token/u);

const lifecycleDiagnosticPrefix = "[candidate-lifecycle-diagnostic] ";
const lifecycleDiagnosticPayload = (overrides = {}) => ({
  project: "desktop-chromium",
  journey: "candidate:user-workflow",
  phase: "user_workflow_cleanup",
  primary_failure_present: false,
  logout_failure_count: 1,
  policy_failure_count: 0,
  close_failure_count: 0,
  ...overrides,
});
const lifecycleDiagnosticLine = (payload = lifecycleDiagnosticPayload()) => (
  `${lifecycleDiagnosticPrefix}${JSON.stringify(payload)}\n`
);
const lifecycleDiagnosticLineAtBytes = (payload, byteLength) => {
  const line = lifecycleDiagnosticLine(payload);
  const padding = byteLength - Buffer.byteLength(line, "utf8");
  assert.ok(padding >= 0);
  return `${line.slice(0, -1)}${" ".repeat(padding)}\n`;
};
const lifecycleTestTitle = "candidate:user-workflow@desktop-chromium";
const validLifecycleLine = lifecycleDiagnosticLine();
const lifecycleMaxCountTitle = "candidate:artifact-identity@desktop-chromium";
const lifecycleMaxCountLine = lifecycleDiagnosticLineAtBytes(lifecycleDiagnosticPayload({
  journey: "candidate:artifact-identity",
  primary_failure_present: true,
  logout_failure_count: 14,
}), 512);
const lifecycleSplitTitle = "candidate:public-content-rendering@desktop-chromium";
const lifecycleSplitLine = lifecycleDiagnosticLine(lifecycleDiagnosticPayload({
  journey: "candidate:public-content-rendering",
  primary_failure_present: true,
  logout_failure_count: 1,
}));
const lifecycleOversizedLine = lifecycleDiagnosticLineAtBytes(lifecycleDiagnosticPayload(), 513);
const pixelInitTitle = "candidate:anonymous-public-routes@pixel-5-chromium";
const pixelInitLine = lifecycleDiagnosticLine(lifecycleDiagnosticPayload({
  project: "pixel-5-chromium",
  journey: "candidate:anonymous-public-routes",
  phase: "session_context_init",
  primary_failure_present: true,
  logout_failure_count: 0,
  close_failure_count: 1,
}));
const lifecycleEvents = [
  { title: lifecycleTestTitle, chunk: "unrelated worker output PRIVATE_LIFECYCLE_MARKER\n" },
  {
    title: lifecycleTestTitle,
    chunk: `${lifecycleDiagnosticPrefix}{malformed-json}\n`,
  },
  {
    title: lifecycleTestTitle,
    chunk: `${validLifecycleLine.trimEnd()}\r\n`,
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleOversizedLine,
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({
      private_path: "/private/session-cookie",
      raw_error: "PRIVATE_LIFECYCLE_MARKER",
    })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({ project: "iphone-13-webkit" })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({ journey: "candidate:artifact-identity" })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({ checkpoint: "private-checkpoint-marker" })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({ phase: "user_workflow" })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({ logout_failure_count: 0 })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({ logout_failure_count: true })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({ policy_failure_count: 15 })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({ close_failure_count: -1 })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({ policy_failure_count: 1.5 })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({
      phase: "session_context_init",
      logout_failure_count: 1,
      close_failure_count: 0,
    })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({
      phase: "session_context_init",
      close_failure_count: 2,
    })),
  },
  {
    title: lifecycleTestTitle,
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({
      phase: "session_context_init",
      policy_failure_count: 1,
      close_failure_count: 0,
    })),
  },
  {
    title: "candidate:anonymous-public-routes@pixel-5-chromium",
    chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({
      project: "pixel-5-chromium",
      journey: "candidate:anonymous-public-routes",
      phase: "session_context_init",
      logout_failure_count: 1,
      close_failure_count: 1,
    })),
  },
  {
    title: "private-extra-title@private-project",
    chunk: validLifecycleLine,
  },
  {
    title: lifecycleTestTitle,
    chunk: Buffer.from(validLifecycleLine.slice(0, 38)),
  },
  {
    title: lifecycleTestTitle,
    chunk: Buffer.from(validLifecycleLine.slice(38)),
  },
  { title: lifecycleTestTitle, chunk: validLifecycleLine },
  { title: lifecycleMaxCountTitle, chunk: lifecycleMaxCountLine },
  { title: lifecycleSplitTitle, chunk: Buffer.from(lifecycleSplitLine.slice(0, 27)) },
  { title: lifecycleSplitTitle, chunk: Buffer.from(lifecycleSplitLine.slice(27)) },
  { title: pixelInitTitle, chunk: pixelInitLine },
];
assert.equal(Buffer.byteLength(lifecycleMaxCountLine, "utf8"), 512);
assert.equal(Buffer.byteLength(lifecycleOversizedLine, "utf8"), 513);
const lifecycleDiagnosticReport = captureReport(allPassed, "passed", lifecycleEvents);
assert.equal(lifecycleDiagnosticReport.status, "passed");
const safeLifecycleLines = reporterOutput.split("\n")
  .filter((line) => line.startsWith("[candidate-lifecycle-diagnostic-safe]"))
  .sort();
assert.deepEqual(safeLifecycleLines, [
  "[candidate-lifecycle-diagnostic-safe] journey=candidate:user-workflow@desktop-chromium project=desktop-chromium phase=user_workflow_cleanup primary_failure_present=false logout_failures=1 policy_failures=0 close_failures=0",
  "[candidate-lifecycle-diagnostic-safe] journey=candidate:artifact-identity@desktop-chromium project=desktop-chromium phase=user_workflow_cleanup primary_failure_present=true logout_failures=14 policy_failures=0 close_failures=0",
  "[candidate-lifecycle-diagnostic-safe] journey=candidate:public-content-rendering@desktop-chromium project=desktop-chromium phase=user_workflow_cleanup primary_failure_present=true logout_failures=1 policy_failures=0 close_failures=0",
  "[candidate-lifecycle-diagnostic-safe] journey=candidate:anonymous-public-routes@pixel-5-chromium project=pixel-5-chromium phase=session_context_init primary_failure_present=true logout_failures=0 policy_failures=0 close_failures=1",
  "[candidate-lifecycle-diagnostic-safe] journey=candidate:user-workflow@desktop-chromium project=desktop-chromium phase=user_workflow_cleanup primary_failure_present=false logout_failures=1 policy_failures=0 close_failures=0",
].sort());
assert.doesNotMatch(reporterOutput, /\[candidate-lifecycle-diagnostic\] |PRIVATE_LIFECYCLE_MARKER|private\/session-cookie|private-checkpoint-marker|raw_error/u);
assert.doesNotMatch(JSON.stringify(lifecycleDiagnosticReport), /\[candidate-lifecycle-diagnostic\]|PRIVATE_LIFECYCLE_MARKER|private\/session-cookie|private-checkpoint-marker|raw_error/u);

const lifecycleCapReport = captureReport(allPassed, "passed", [{
  title: lifecycleTestTitle,
  chunk: validLifecycleLine.repeat(16),
}, {
  title: lifecycleTestTitle,
  chunk: validLifecycleLine,
}]);
assert.equal(lifecycleCapReport.status, "passed");
const cappedLifecycleLines = reporterOutput.split("\n")
  .filter((line) => line.startsWith("[candidate-lifecycle-diagnostic-safe]"));
assert.equal(cappedLifecycleLines.length, 15);
assert.ok(cappedLifecycleLines.every((line) => line === (
  "[candidate-lifecycle-diagnostic-safe] journey=candidate:user-workflow@desktop-chromium project=desktop-chromium phase=user_workflow_cleanup primary_failure_present=false logout_failures=1 policy_failures=0 close_failures=0"
)));
assert.doesNotMatch(reporterOutput, /\[candidate-lifecycle-diagnostic\] /u);
assert.doesNotMatch(JSON.stringify(lifecycleCapReport), /\[candidate-lifecycle-diagnostic\]/u);

const rscDrainPrefix = "[candidate-rsc-drain-diagnostic] ";
const rscDrainPayload = (overrides = {}) => ({
  project: "desktop-chromium",
  browser: "chromium",
  journey: "candidate:anonymous-public-routes",
  checkpoint: "tournament_list_navigation",
  phase: "request_ledger",
  abort_kind: "timeout",
  timeout_ms: 10_000,
  elapsed_ms: 10_000,
  initial_pending_count: 1,
  current_pending_count: 1,
  observed_request_count: 1,
  response_headers_received_count: 1,
  body_pending_count: 1,
  prefetch_hint_count: 1,
  terminal_event_count: 0,
  request_failure_count: 0,
  policy_failure_count: 0,
  policy_failures_truncated: false,
  ledger_overflow: false,
  stable_empty_frames: 0,
  ...overrides,
});
const rscDrainLine = (payload = rscDrainPayload()) => `${rscDrainPrefix}${JSON.stringify(payload)}\n`;
const rscDrainTitle = "candidate:anonymous-public-routes@desktop-chromium";
const rscDrainFailures = allPassed.map((result) => result.title === rscDrainTitle ? {
  ...result,
  status: "failed",
  errors: [{
    message: "Candidate route RSC request did not settle before navigation.",
    location: { file: candidateSourceFile, line: 3023, column: 45 },
  }],
} : result);
const invalidRscDrainEvents = [
  { title: rscDrainTitle, chunk: `${rscDrainPrefix}{malformed-json}\n` },
  { title: rscDrainTitle, chunk: `${rscDrainLine().trimEnd()}\r\n` },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({
    private_url: "https://private.invalid/path?secret=token",
    raw_headers: "PRIVATE_RSC_MARKER",
  })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ project: "iphone-13-webkit" })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ browser: "private-browser" })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ journey: "candidate:user-workflow" })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ checkpoint: "private-checkpoint" })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ phase: "private-phase" })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ abort_kind: "private-abort" })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ abort_kind: "request_failure", request_failure_count: 0 })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ abort_kind: "policy_failure", policy_failure_count: 0 })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ abort_kind: "policy_failure", policy_failures_truncated: "yes" })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ abort_kind: "ledger_overflow", ledger_overflow: false })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ timeout_ms: 10_001 })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ current_pending_count: 2 })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ body_pending_count: 2 })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({ terminal_event_count: 2 })) },
  { title: "candidate:anonymous-public-routes@private-project", chunk: rscDrainLine() },
];
const rscDrainEvents = [
  ...invalidRscDrainEvents,
  { title: rscDrainTitle, chunk: Buffer.from(rscDrainLine().slice(0, 40)) },
  { title: rscDrainTitle, chunk: Buffer.from(rscDrainLine().slice(40)) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({
    phase: "browser_frames",
    current_pending_count: 0,
    body_pending_count: 0,
    prefetch_hint_count: 0,
    terminal_event_count: 1,
    stable_empty_frames: 1,
  })) },
  { title: rscDrainTitle, chunk: rscDrainLine() },
];
const rscDrainReport = captureReport(rscDrainFailures, "failed", rscDrainEvents);
assert.equal(rscDrainReport.status, "failed");
const safeRscDrainLines = reporterOutput.split("\n")
  .filter((line) => line.startsWith("[candidate-rsc-drain-diagnostic-safe]"));
assert.deepEqual(safeRscDrainLines, [
  "[candidate-rsc-drain-diagnostic-safe] journey=candidate:anonymous-public-routes@desktop-chromium project=desktop-chromium browser=chromium checkpoint=tournament_list_navigation phase=request_ledger abort=timeout elapsed_ms=10000 timeout_ms=10000 pending_start=1 pending_current=1 observed=1 response_headers=1 body_pending=1 prefetch_hint=1 terminal_events=0 request_failures=0 policy_failures=0 policy_failures_truncated=false ledger_overflow=false stable_empty_frames=0",
  "[candidate-rsc-drain-diagnostic-safe] journey=candidate:anonymous-public-routes@desktop-chromium project=desktop-chromium browser=chromium checkpoint=tournament_list_navigation phase=browser_frames abort=timeout elapsed_ms=10000 timeout_ms=10000 pending_start=1 pending_current=0 observed=1 response_headers=1 body_pending=0 prefetch_hint=0 terminal_events=1 request_failures=0 policy_failures=0 policy_failures_truncated=false ledger_overflow=false stable_empty_frames=1",
]);
assert.doesNotMatch(reporterOutput, /candidate-rsc-drain-diagnostic\] |private\.invalid|secret=token|PRIVATE_RSC_MARKER|private-checkpoint|private-phase/u);
assert.doesNotMatch(JSON.stringify(rscDrainReport), /candidate-rsc-drain-diagnostic|private\.invalid|secret=token|PRIVATE_RSC_MARKER/u);

const tournamentListRscFailurePrefix = "[candidate-tournament-list-rsc-failure-diagnostic] ";
const tournamentListRscFailurePayload = (overrides = {}) => ({
  project: "desktop-chromium",
  journey: "candidate:anonymous-public-routes",
  phase: "outside_captured_drain",
  first_link_start: "activation",
  first_link_failure: "destination",
  first_flight: "unmarked_tree",
  category: "unexpected_request_failure",
  failure_count: 1,
  captured_drain_failure_count: 0,
  outside_drain_failure_count: 1,
  expected_cancellation_count: 1,
  policy_failure_count: 1,
  truncated: false,
  ...overrides,
});
const tournamentListRscFailureLine = (payload = tournamentListRscFailurePayload()) => (
  `${tournamentListRscFailurePrefix}${JSON.stringify(payload)}\n`
);
const invalidTournamentListRscFailureEvents = [
  { title: rscDrainTitle, chunk: `${tournamentListRscFailurePrefix}{malformed-json}\n` },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({
    raw_url: "https://private.invalid/tournaments?_rsc=PRIVATE_TOURNAMENT_RSC",
  })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ journey: "candidate:user-workflow" })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ project: "private-project" })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ phase: "private-phase" })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ first_link_start: "private-phase" })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ first_link_failure: "private-phase" })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ first_link_start: undefined })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ first_flight: "private-phase" })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ first_flight: undefined })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ category: "private-category" })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ failure_count: 513 })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ outside_drain_failure_count: 0 })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({ truncated: true })) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({
    phase: "failure_event_ledger",
    category: "counter_saturated",
    failure_count: 0,
    outside_drain_failure_count: 0,
    expected_cancellation_count: 0,
    truncated: true,
  })) },
  { title: "candidate:anonymous-public-routes@private-project", chunk: tournamentListRscFailureLine() },
];
const tournamentListRscFailureEvents = [
  ...invalidTournamentListRscFailureEvents,
  { title: rscDrainTitle, chunk: Buffer.from(tournamentListRscFailureLine().slice(0, 37)) },
  { title: rscDrainTitle, chunk: Buffer.from(tournamentListRscFailureLine().slice(37)) },
  { title: rscDrainTitle, chunk: tournamentListRscFailureLine(tournamentListRscFailurePayload({
    phase: "captured_drain_snapshot",
    outside_drain_failure_count: 0,
    captured_drain_failure_count: 1,
  })) },
];
const tournamentListRscFailureReport = captureReport(rscDrainFailures, "failed", tournamentListRscFailureEvents);
assert.equal(tournamentListRscFailureReport.status, "failed");
assert.deepEqual(reporterOutput.split("\n")
  .filter((line) => line.startsWith("[candidate-tournament-list-rsc-failure-safe]")), [
  "[candidate-tournament-list-rsc-failure-safe] journey=candidate:anonymous-public-routes@desktop-chromium"
    + " project=desktop-chromium phase=outside_captured_drain category=unexpected_request_failure"
    + " first_link_start=activation first_link_failure=destination"
    + " first_flight=unmarked_tree"
    + " failures=1 captured_drain_failures=0 outside_drain_failures=1 expected_cancellations=1"
    + " policy_failures=1 truncated=false",
]);
assert.doesNotMatch(reporterOutput, /candidate-tournament-list-rsc-failure-diagnostic\] |private\.invalid|PRIVATE_TOURNAMENT_RSC|private-project|private-phase|private-category/u);
assert.doesNotMatch(JSON.stringify(tournamentListRscFailureReport), /candidate-tournament-list-rsc-failure-diagnostic|private\.invalid|PRIVATE_TOURNAMENT_RSC/u);

const readinessRscDrainReport = captureReport(rscDrainFailures, "failed", [{
  title: rscDrainTitle,
  chunk: rscDrainLine(rscDrainPayload({
    phase: "readiness_frames",
    abort_kind: "policy_failure",
    current_pending_count: 0,
    policy_failure_count: 1,
    body_pending_count: 0,
    prefetch_hint_count: 0,
    terminal_event_count: 0,
  })),
}]);
assert.equal(readinessRscDrainReport.status, "failed");
assert.deepEqual(reporterOutput.split("\n")
  .filter((line) => line.startsWith("[candidate-rsc-drain-diagnostic-safe]")), [
  "[candidate-rsc-drain-diagnostic-safe] journey=candidate:anonymous-public-routes@desktop-chromium project=desktop-chromium browser=chromium checkpoint=tournament_list_navigation phase=readiness_frames abort=policy_failure elapsed_ms=10000 timeout_ms=10000 pending_start=1 pending_current=0 observed=1 response_headers=1 body_pending=0 prefetch_hint=0 terminal_events=0 request_failures=0 policy_failures=1 policy_failures_truncated=false ledger_overflow=false stable_empty_frames=0",
]);

const earlyRscDrainReport = captureReport(rscDrainFailures, "failed", [
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({
    abort_kind: "request_failure",
    request_failure_count: 1,
  })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({
    phase: "readiness_frames",
    abort_kind: "policy_failure",
    current_pending_count: 0,
    policy_failure_count: 1,
    body_pending_count: 0,
    prefetch_hint_count: 0,
    terminal_event_count: 0,
  })) },
  { title: rscDrainTitle, chunk: rscDrainLine(rscDrainPayload({
    abort_kind: "ledger_overflow",
    ledger_overflow: true,
  })) },
]);
assert.equal(earlyRscDrainReport.status, "failed");
const safeEarlyRscDrainLines = reporterOutput.split("\n")
  .filter((line) => line.startsWith("[candidate-rsc-drain-diagnostic-safe]"));
assert.deepEqual(safeEarlyRscDrainLines, [
  "[candidate-rsc-drain-diagnostic-safe] journey=candidate:anonymous-public-routes@desktop-chromium project=desktop-chromium browser=chromium checkpoint=tournament_list_navigation phase=request_ledger abort=request_failure elapsed_ms=10000 timeout_ms=10000 pending_start=1 pending_current=1 observed=1 response_headers=1 body_pending=1 prefetch_hint=1 terminal_events=0 request_failures=1 policy_failures=0 policy_failures_truncated=false ledger_overflow=false stable_empty_frames=0",
  "[candidate-rsc-drain-diagnostic-safe] journey=candidate:anonymous-public-routes@desktop-chromium project=desktop-chromium browser=chromium checkpoint=tournament_list_navigation phase=readiness_frames abort=policy_failure elapsed_ms=10000 timeout_ms=10000 pending_start=1 pending_current=0 observed=1 response_headers=1 body_pending=0 prefetch_hint=0 terminal_events=0 request_failures=0 policy_failures=1 policy_failures_truncated=false ledger_overflow=false stable_empty_frames=0",
]);
assert.doesNotMatch(reporterOutput, /candidate-rsc-drain-diagnostic\] |private\.invalid|secret=token|PRIVATE_RSC_MARKER/u);
assert.doesNotMatch(JSON.stringify(earlyRscDrainReport), /candidate-rsc-drain-diagnostic|private\.invalid|secret=token|PRIVATE_RSC_MARKER/u);

const overflowRscDrainReport = captureReport(rscDrainFailures, "failed", [{
  title: rscDrainTitle,
  chunk: rscDrainLine(rscDrainPayload({
    abort_kind: "ledger_overflow",
    ledger_overflow: true,
  })),
}]);
assert.equal(overflowRscDrainReport.status, "failed");
assert.deepEqual(reporterOutput.split("\n")
  .filter((line) => line.startsWith("[candidate-rsc-drain-diagnostic-safe]")), [
  "[candidate-rsc-drain-diagnostic-safe] journey=candidate:anonymous-public-routes@desktop-chromium project=desktop-chromium browser=chromium checkpoint=tournament_list_navigation phase=request_ledger abort=ledger_overflow elapsed_ms=10000 timeout_ms=10000 pending_start=1 pending_current=1 observed=1 response_headers=1 body_pending=1 prefetch_hint=1 terminal_events=0 request_failures=0 policy_failures=0 policy_failures_truncated=false ledger_overflow=true stable_empty_frames=0",
]);
assert.doesNotMatch(reporterOutput, /candidate-rsc-drain-diagnostic\] |private\.invalid|secret=token|PRIVATE_RSC_MARKER/u);
assert.doesNotMatch(JSON.stringify(overflowRscDrainReport), /candidate-rsc-drain-diagnostic|private\.invalid|secret=token|PRIVATE_RSC_MARKER/u);

const primaryLifecycleReport = captureReport(allPassed, "passed", [{
  title: lifecycleTestTitle,
  chunk: lifecycleDiagnosticLine(lifecycleDiagnosticPayload({
    primary_failure_present: true,
    logout_failure_count: 1,
    close_failure_count: 0,
  })),
}]);
assert.equal(primaryLifecycleReport.status, "passed");
assert.match(reporterOutput, /phase=user_workflow_cleanup primary_failure_present=true logout_failures=1 policy_failures=0 close_failures=0/u);

const workflowCleanupDiagnosticPrefix = "[candidate-workflow-cleanup-diagnostic] ";
const workflowCleanupTitle = "candidate:user-workflow@desktop-chromium";
const workflowCleanupPayload = (overrides = {}) => ({
  project: "desktop-chromium",
  journey: "candidate:user-workflow",
  checkpoint: "user_workflow_cleanup",
  primary_failure_present: true,
  logout_failure_count: 2,
  cleanup_truncated: false,
  logout_failures: [
    {
      role: "organizer",
      stage: "logout_status",
      expected_status: 204,
      actual_status: 401,
      error_class: "other",
    },
    {
      role: "roster",
      stage: "csrf",
      expected_status: 200,
      actual_status: "unavailable",
      error_class: "timeout",
    },
  ],
  ...overrides,
});
const workflowCleanupLine = (payload = workflowCleanupPayload()) => (
  `${workflowCleanupDiagnosticPrefix}${JSON.stringify(payload)}\n`
);
const workflowCleanupLineAtBytes = (payload, byteLength) => {
  const line = workflowCleanupLine(payload);
  const padding = byteLength - Buffer.byteLength(line, "utf8");
  assert.ok(padding >= 0);
  return `${line.slice(0, -1)}${" ".repeat(padding)}\n`;
};
const workflowCleanupEvent = (payload, title = workflowCleanupTitle) => ({
  title,
  chunk: workflowCleanupLine(payload),
});
const workflowCleanupReport = (status, events = [workflowCleanupEvent(workflowCleanupPayload())], runStatus = "passed") => captureReport(
  allPassed.map((entry) => entry.title === workflowCleanupTitle ? { ...entry, status } : entry),
  runStatus,
  events,
);

const workflowCleanupFailure = workflowCleanupReport("failed", [
  { title: workflowCleanupTitle, chunk: Buffer.from(workflowCleanupLine().slice(0, 97)) },
  { title: workflowCleanupTitle, chunk: Buffer.from(workflowCleanupLine().slice(97)) },
  workflowCleanupEvent(workflowCleanupPayload()),
  workflowCleanupEvent(workflowCleanupPayload()),
]);
assert.equal(workflowCleanupFailure.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-workflow-cleanup-diagnostic-safe\]/gu) ?? []).length, 1);
assert.match(reporterOutput,
  /project=desktop-chromium checkpoint=user_workflow_cleanup primary_failure_present=true logout_failure_count=2 cleanup_truncated=false logout_failures=organizer:logout_status:204:401:other,roster:csrf:200:unavailable:timeout/u);
assert.doesNotMatch(reporterOutput, /candidate-workflow-cleanup-diagnostic\] /u);

for (const status of ["failed", "timedOut", "interrupted"]) {
  const report = workflowCleanupReport(status);
  assert.equal(report.status, "failed");
  assert.equal((reporterOutput.match(/\[candidate-workflow-cleanup-diagnostic-safe\]/gu) ?? []).length, 1);
}

const workflowCleanupPassedResult = workflowCleanupReport("passed", [workflowCleanupEvent(workflowCleanupPayload())]);
assert.equal(workflowCleanupPassedResult.status, "passed");
assert.doesNotMatch(reporterOutput, /candidate-workflow-cleanup-diagnostic-safe/u);
const workflowCleanupRunFailureOnly = workflowCleanupReport(
  "passed",
  [workflowCleanupEvent(workflowCleanupPayload())],
  "failed",
);
assert.equal(workflowCleanupRunFailureOnly.status, "failed");
assert.doesNotMatch(reporterOutput, /candidate-workflow-cleanup-diagnostic-safe/u);

const workflowCleanupMaxFailures = Array.from({ length: 14 }, (_, index) => ({
  role: index === 0 ? "organizer" : index === 1 ? "player" : "roster",
  stage: ["csrf", "logout_request", "logout_status", "session_check_request", "session_check_status"][index % 5],
  expected_status: [200, 204, 204, 401, 401][index % 5],
  actual_status: index % 2 === 0 ? 500 : "unavailable",
  error_class: index % 2 === 0 ? "error" : "timeout",
}));
const workflowCleanupMaxPayload = workflowCleanupPayload({
  logout_failure_count: 14,
  cleanup_truncated: false,
  logout_failures: workflowCleanupMaxFailures,
});
const workflowCleanupMaxLine = workflowCleanupLineAtBytes(workflowCleanupMaxPayload, 4096);
assert.equal(Buffer.byteLength(workflowCleanupMaxLine, "utf8"), 4096);
const workflowCleanupMaxReport = workflowCleanupReport("failed", [{ title: workflowCleanupTitle, chunk: workflowCleanupMaxLine }]);
assert.equal(workflowCleanupMaxReport.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-workflow-cleanup-diagnostic-safe\]/gu) ?? []).length, 1);
assert.match(reporterOutput, /logout_failure_count=14 cleanup_truncated=false/u);

const workflowCleanupTruncatedReport = workflowCleanupReport("failed", [workflowCleanupEvent(workflowCleanupPayload({
  logout_failure_count: 14,
  cleanup_truncated: true,
  logout_failures: [workflowCleanupPayload().logout_failures[0]],
}))]);
assert.equal(workflowCleanupTruncatedReport.status, "failed");
assert.match(reporterOutput, /logout_failure_count=14 cleanup_truncated=true logout_failures=organizer:logout_status:204:401:other/u);

const invalidWorkflowCleanup = (mutate) => {
  const payload = structuredClone(workflowCleanupPayload());
  mutate(payload);
  return payload;
};
const invalidWorkflowCleanupEvents = [
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.private_message = "PRIVATE_CLEANUP_MARKER"; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.project = "private-project"; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.journey = "candidate:public-content-rendering"; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.checkpoint = "private-checkpoint"; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.primary_failure_present = "true"; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.logout_failure_count = 0; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.logout_failure_count = 15; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.cleanup_truncated = "false"; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.logout_failures[0].private_id = "PRIVATE_CLEANUP_MARKER"; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.logout_failures[0].role = "PRIVATE_CLEANUP_MARKER"; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.logout_failures[0].stage = "PRIVATE_CLEANUP_MARKER"; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.logout_failures[0].expected_status = 99; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.logout_failures[0].actual_status = "401"; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.logout_failures[0].error_class = "PRIVATE_CLEANUP_MARKER"; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.logout_failure_count = 3; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => { payload.cleanup_truncated = true; })),
  workflowCleanupEvent(invalidWorkflowCleanup((payload) => {
    payload.logout_failure_count = 14;
    payload.cleanup_truncated = true;
    payload.logout_failures = Array(15).fill(payload.logout_failures[0]);
  })),
  workflowCleanupEvent(workflowCleanupPayload(), "private-extra-title@private-project"),
  { title: workflowCleanupTitle, chunk: workflowCleanupLineAtBytes(workflowCleanupPayload(), 4097) },
  { title: workflowCleanupTitle, chunk: `${workflowCleanupLine().trimEnd()}\r\n` },
];
for (const invalidEvent of invalidWorkflowCleanupEvents) {
  const rejectedCleanup = workflowCleanupReport("failed", [invalidEvent]);
  assert.equal(rejectedCleanup.status, "failed");
  assert.equal((reporterOutput.match(/\[candidate-workflow-cleanup-diagnostic-safe\]/gu) ?? []).length, 0);
  assert.doesNotMatch(reporterOutput,
    /candidate-workflow-cleanup-diagnostic\] |PRIVATE_CLEANUP_MARKER|private-project|private-extra-title/u);
  assert.doesNotMatch(JSON.stringify(rejectedCleanup),
    /candidate-workflow-cleanup-diagnostic|PRIVATE_CLEANUP_MARKER|private-project/u);
}

const imageDiagnosticPrefix = "[candidate-image-diagnostic] ";
const imageDiagnosticTitle = "candidate:public-content-rendering@desktop-chromium";
const imageDiagnosticPayload = {
  project: "desktop-chromium",
  checkpoint: "objective_icons",
  probes: [
    {
      index: 0,
      request_count: 1,
      route_hit_count: 1,
      fulfilled: true,
      status: 200,
      mime: "image_png",
      failure: "none",
      csp_allowed: true,
      source_match: true,
    },
    {
      index: 1,
      request_count: 0,
      route_hit_count: 0,
      fulfilled: false,
      status: "invalid",
      mime: "missing",
      failure: "not_requested",
      csp_allowed: "unavailable",
      source_match: "unavailable",
    },
  ],
  dom: {
    availability: "available",
    image_count: 2,
    fallback_count: 1,
    loaded_count: 1,
    dimensions_count: 2,
    global_image_count: 12,
    global_fallback_count: 1,
  },
  csp: {
    img_src_matches_expected: true,
    img_src_violation_count: 0,
  },
};
const cloneImagePayload = () => JSON.parse(JSON.stringify(imageDiagnosticPayload));
const imageDiagnosticLine = (payload) => `${imageDiagnosticPrefix}${JSON.stringify(payload)}\n`;
const imageDiagnosticEvent = (title, payload) => ({ title, chunk: imageDiagnosticLine(payload) });
const imageProjectTitle = (project) => `candidate:public-content-rendering@${project}`;

const desktopImageLine = imageDiagnosticLine(imageDiagnosticPayload);
const desktopImageLineBytes = Buffer.byteLength(desktopImageLine, "utf8");
assert.ok(desktopImageLineBytes <= 1024);
const exactLimitImageLine = `${desktopImageLine.slice(0, -1)}${" ".repeat(1024 - desktopImageLineBytes)}\n`;
assert.equal(Buffer.byteLength(exactLimitImageLine, "utf8"), 1024);
const desktopImageBytes = Buffer.from(exactLimitImageLine, "utf8");
const firstImageSplit = 13;
const secondImageSplit = Math.floor(desktopImageBytes.length / 2);
const imageDiagnosticEvents = [
  { title: imageDiagnosticTitle, chunk: desktopImageBytes.subarray(0, firstImageSplit) },
  { title: imageDiagnosticTitle, chunk: desktopImageBytes.subarray(firstImageSplit, secondImageSplit) },
  { title: imageDiagnosticTitle, chunk: desktopImageBytes.subarray(secondImageSplit) },
  imageDiagnosticEvent(imageProjectTitle("pixel-5-chromium"), {
    ...cloneImagePayload(),
    project: "pixel-5-chromium",
    probes: [0, 1].map((index) => ({
      index,
      request_count: "unavailable",
      route_hit_count: "unavailable",
      fulfilled: false,
      status: "unavailable",
      mime: "unavailable",
      failure: "unavailable",
      csp_allowed: "unavailable",
      source_match: "unavailable",
    })),
    dom: {
      availability: "page_closed",
      image_count: "unavailable",
      fallback_count: "unavailable",
      loaded_count: "unavailable",
      dimensions_count: "unavailable",
      global_image_count: "unavailable",
      global_fallback_count: "unavailable",
    },
    csp: {
      img_src_matches_expected: "unavailable",
      img_src_violation_count: "unavailable",
    },
  }),
  imageDiagnosticEvent(imageProjectTitle("iphone-13-webkit"), {
    ...cloneImagePayload(),
    project: "iphone-13-webkit",
    probes: [0, 1].map((index) => ({
      index,
      request_count: "unavailable",
      route_hit_count: "unavailable",
      fulfilled: false,
      status: "unavailable",
      mime: "unavailable",
      failure: "unavailable",
      csp_allowed: "unavailable",
      source_match: "unavailable",
    })),
    dom: {
      availability: "unavailable",
      image_count: "unavailable",
      fallback_count: "unavailable",
      loaded_count: "unavailable",
      dimensions_count: "unavailable",
      global_image_count: "unavailable",
      global_fallback_count: "unavailable",
    },
    csp: {
      img_src_matches_expected: "unavailable",
      img_src_violation_count: "unavailable",
    },
  }),
];
assert.ok(firstImageSplit < secondImageSplit);
assert.ok(secondImageSplit < desktopImageBytes.length);
const imageDiagnosticReport = captureReport(allPassed, "passed", imageDiagnosticEvents);
assert.equal(imageDiagnosticReport.status, "passed");
const safeImageLines = reporterOutput.split("\n").filter((line) => line.startsWith("[candidate-image-diagnostic-safe]"));
assert.equal(safeImageLines.length, 3);
assert.equal(safeImageLines[0],
  "[candidate-image-diagnostic-safe] journey=candidate:public-content-rendering@desktop-chromium project=desktop-chromium checkpoint=objective_icons"
  + " probe0_requests=1 probe0_route_hits=1 probe0_fulfilled=true probe0_status=200 probe0_mime=image_png probe0_failure=none probe0_csp_allowed=true probe0_source_match=true"
  + " probe1_requests=0 probe1_route_hits=0 probe1_fulfilled=false probe1_status=invalid probe1_mime=missing probe1_failure=not_requested probe1_csp_allowed=unavailable probe1_source_match=unavailable"
  + " probe_image_count=2 probe_fallback_count=1 probe_loaded_count=1 probe_dimensions_count=2 global_image_count=12 global_fallback_count=1"
  + " img_src_matches_expected=true img_src_violation_count=0");
assert.ok(safeImageLines[1].includes("journey=candidate:public-content-rendering@pixel-5-chromium project=pixel-5-chromium"));
assert.ok(safeImageLines[1].includes("probe_image_count=unavailable probe_fallback_count=unavailable"));
assert.ok(safeImageLines[2].includes("journey=candidate:public-content-rendering@iphone-13-webkit project=iphone-13-webkit"));
assert.doesNotMatch(reporterOutput, /\[candidate-image-diagnostic\] /u);
assert.doesNotMatch(JSON.stringify(imageDiagnosticReport), /\[candidate-image-diagnostic\]/u);

const maximumImagePayload = cloneImagePayload();
maximumImagePayload.probes[0] = {
  index: 0,
  request_count: 255,
  route_hit_count: 255,
  fulfilled: true,
  status: 599,
  mime: "other",
  failure: "unknown",
  csp_allowed: "unavailable",
  source_match: "unavailable",
};
maximumImagePayload.probes[1] = {
  index: 1,
  request_count: 1,
  route_hit_count: 1,
  fulfilled: false,
  status: 403,
  mime: "other_image",
  failure: "blocked_csp",
  csp_allowed: false,
  source_match: false,
};
maximumImagePayload.dom = {
  availability: "available",
  image_count: 255,
  fallback_count: 255,
  loaded_count: 255,
  dimensions_count: 255,
  global_image_count: 255,
  global_fallback_count: 255,
};
maximumImagePayload.csp.img_src_matches_expected = "unavailable";
maximumImagePayload.csp.img_src_violation_count = 255;
const maximumImageReport = captureReport(allPassed, "passed", [
  imageDiagnosticEvent(imageDiagnosticTitle, maximumImagePayload),
]);
assert.equal(maximumImageReport.status, "passed");
assert.equal((reporterOutput.match(/\[candidate-image-diagnostic-safe\]/gu) ?? []).length, 1);
assert.ok(reporterOutput.includes("probe0_requests=255 probe0_route_hits=255 probe0_fulfilled=true probe0_status=599"));
assert.ok(reporterOutput.includes("probe1_status=403 probe1_mime=other_image probe1_failure=blocked_csp probe1_csp_allowed=false probe1_source_match=false"));
assert.ok(reporterOutput.includes("probe_image_count=255 probe_fallback_count=255 probe_loaded_count=255 probe_dimensions_count=255"));
assert.ok(reporterOutput.includes("img_src_matches_expected=unavailable img_src_violation_count=255"));

const acceptedImageFailures = ["blocked_cross_origin_policy", "blocked_client", "network", "decode", "other"];
for (const failure of acceptedImageFailures) {
  const payload = cloneImagePayload();
  payload.probes[0] = {
    ...payload.probes[0],
    request_count: 1,
    route_hit_count: 1,
    fulfilled: false,
    status: 403,
    mime: "other_image",
    failure,
    csp_allowed: false,
    source_match: false,
  };
  const failureReport = captureReport(allPassed, "passed", [
    imageDiagnosticEvent(imageDiagnosticTitle, payload),
  ]);
  assert.equal(failureReport.status, "passed");
  assert.ok(reporterOutput.includes(`probe0_failure=${failure}`));
}

const invalidImageEvent = (mutate, title = imageDiagnosticTitle) => {
  const payload = cloneImagePayload();
  mutate(payload);
  return imageDiagnosticEvent(title, payload);
};
const oversizedImageLine = `${imageDiagnosticLine(imageDiagnosticPayload).slice(0, -1)}${" ".repeat(1024)}\n`;
assert.ok(Buffer.byteLength(oversizedImageLine, "utf8") > 1024);
const invalidImageEvents = [
  { title: imageDiagnosticTitle, chunk: `${imageDiagnosticPrefix}{malformed-json}\n` },
  { title: imageDiagnosticTitle, chunk: `${imageDiagnosticLine(imageDiagnosticPayload).trimEnd()}\r\n` },
  { title: imageDiagnosticTitle, chunk: oversizedImageLine },
  invalidImageEvent((payload) => {
    payload.source = "https://private-image.local/assets/private-token";
    payload.body = "PRIVATE_IMAGE_BODY_MARKER";
    payload.raw_error = "PRIVATE_IMAGE_ERROR_MARKER";
  }),
  invalidImageEvent((payload) => { payload.project = "pixel-5-chromium"; }),
  invalidImageEvent((payload) => { payload.project = "private-project"; }),
  invalidImageEvent((payload) => { payload.checkpoint = "private-checkpoint"; }),
  invalidImageEvent((payload) => { payload.probes.reverse(); }),
  invalidImageEvent((payload) => { payload.probes.pop(); }),
  invalidImageEvent((payload) => { payload.probes.push({ ...payload.probes[1], index: 2 }); }),
  invalidImageEvent((payload) => { payload.probes[0].request_url = "https://private-image.local/"; }),
  invalidImageEvent((payload) => { payload.dom.private_detail = "PRIVATE_IMAGE_BODY_MARKER"; }),
  invalidImageEvent((payload) => { payload.csp.private_detail = "PRIVATE_IMAGE_ERROR_MARKER"; }),
  invalidImageEvent((payload) => { payload.probes[0].request_count = 256; }),
  invalidImageEvent((payload) => { payload.probes[0].request_count = -1; }),
  invalidImageEvent((payload) => { payload.probes[0].request_count = 1.5; }),
  invalidImageEvent((payload) => { payload.probes[0].route_hit_count = 2; }),
  invalidImageEvent((payload) => { payload.probes[0].fulfilled = true; payload.probes[0].route_hit_count = 0; }),
  invalidImageEvent((payload) => { payload.probes[0].status = 600; }),
  invalidImageEvent((payload) => { payload.probes[0].status = 99; }),
  invalidImageEvent((payload) => { payload.probes[0].mime = "image/png https://private-image.local/"; }),
  invalidImageEvent((payload) => { payload.probes[0].failure = "PRIVATE_IMAGE_ERROR_MARKER"; }),
  invalidImageEvent((payload) => { payload.probes[0].fulfilled = "true"; }),
  invalidImageEvent((payload) => { payload.probes[0].csp_allowed = "true"; }),
  invalidImageEvent((payload) => { payload.probes[0].source_match = "https://private-image.local/source"; }),
  invalidImageEvent((payload) => { payload.probes[0].request_count = 0; payload.probes[0].failure = "none"; }),
  invalidImageEvent((payload) => {
    payload.probes[0].request_count = "unavailable";
    payload.probes[0].route_hit_count = 0;
  }),
  invalidImageEvent((payload) => { payload.dom.image_count = 1; payload.dom.loaded_count = 2; }),
  invalidImageEvent((payload) => { payload.dom.dimensions_count = 3; }),
  invalidImageEvent((payload) => { payload.dom.availability = "unavailable"; }),
  invalidImageEvent((payload) => { payload.dom.global_image_count = 256; }),
  invalidImageEvent((payload) => { payload.csp.img_src_matches_expected = "true"; }),
  invalidImageEvent((payload) => { payload.csp.img_src_violation_count = 256; }),
  imageDiagnosticEvent("candidate:artifact-identity@desktop-chromium", cloneImagePayload()),
  imageDiagnosticEvent("candidate:public-content-rendering@private-project", {
    ...cloneImagePayload(),
    project: "private-project",
  }),
];
const rejectedImageReport = captureReport(allPassed, "passed", invalidImageEvents);
assert.equal(rejectedImageReport.status, "passed");
assert.equal((reporterOutput.match(/\[candidate-image-diagnostic-safe\]/gu) ?? []).length, 0);
assert.doesNotMatch(reporterOutput, /\[candidate-image-diagnostic\] /u);
assert.doesNotMatch(reporterOutput, /private-image\.local|private-token|PRIVATE_IMAGE_BODY_MARKER|PRIVATE_IMAGE_ERROR_MARKER/u);
assert.doesNotMatch(JSON.stringify(rejectedImageReport), /private-image\.local|private-token|PRIVATE_IMAGE_BODY_MARKER|PRIVATE_IMAGE_ERROR_MARKER/u);

const pageImageStatePrefix = "[candidate-page-image-state-diagnostic] ";
const pageImageStateJourney = "candidate:anonymous-public-routes";
const pageImageStateProjectTitle = (project) => `${pageImageStateJourney}@${project}`;
const pageImageStatePayload = (project = "desktop-chromium", overrides = {}) => ({
  project,
  journey: pageImageStateJourney,
  checkpoint: "home_mobile_navigation",
  failure_count: 7,
  truncated: false,
  image_states: [
    {
      source_class: "hero_asset",
      document_relation: "old_document",
      current_selection: "not_current_src",
      decode_state: "incomplete",
      ownership: "captured_active",
      count: 1,
    },
    {
      source_class: "rank_asset",
      document_relation: "destination_document",
      current_selection: "current_src",
      decode_state: "decoded",
      ownership: "captured_closed",
      count: 1,
    },
    {
      source_class: "other_public_asset",
      document_relation: "same_url_ambiguous",
      current_selection: "unavailable",
      decode_state: "zero_dimensions",
      ownership: "started_during_navigation",
      count: 1,
    },
    {
      source_class: "other_local",
      document_relation: "unknown",
      current_selection: "not_current_src",
      decode_state: "not_selected",
      ownership: "started_during_page_close",
      count: 1,
    },
    {
      source_class: "external",
      document_relation: "old_document",
      current_selection: "current_src",
      decode_state: "unavailable",
      ownership: "outside_action",
      count: 1,
    },
    {
      source_class: "invalid",
      document_relation: "destination_document",
      current_selection: "unavailable",
      decode_state: "incomplete",
      ownership: "navigation",
      count: 1,
    },
    {
      source_class: "other_public_asset",
      document_relation: "unknown",
      current_selection: "not_current_src",
      decode_state: "decoded",
      ownership: "untracked",
      count: 1,
    },
  ],
  ...overrides,
});
const pageImageStateLine = (payload) => `${pageImageStatePrefix}${JSON.stringify(payload)}\n`;
const pageImageStateLineAtBytes = (payload, byteLength) => {
  const line = pageImageStateLine(payload);
  const padding = byteLength - Buffer.byteLength(line, "utf8");
  assert.ok(padding >= 0);
  return `${line.slice(0, -1)}${" ".repeat(padding)}\n`;
};
const pageImageStateEvent = (project, payload = pageImageStatePayload(project)) => ({
  title: pageImageStateProjectTitle(project),
  chunk: pageImageStateLine(payload),
});
const pageImageStateReport = (project, status, events, runStatus = "passed") => {
  const title = pageImageStateProjectTitle(project);
  return captureReport(
    allPassed.map((entry) => entry.title === title ? { ...entry, status } : entry),
    runStatus,
    events,
  );
};

const pageImageStateProjects = [
  ["desktop-chromium", "failed"],
  ["pixel-5-chromium", "timedOut"],
  ["iphone-13-webkit", "interrupted"],
];
for (const [project, status] of pageImageStateProjects) {
  const payload = pageImageStatePayload(project);
  const line = pageImageStateLine(payload);
  const split = Math.floor(Buffer.byteLength(line, "utf8") / 2);
  const bytes = Buffer.from(line, "utf8");
  const report = pageImageStateReport(project, status, [
    { title: pageImageStateProjectTitle(project), chunk: bytes.subarray(0, split) },
    { title: pageImageStateProjectTitle(project), chunk: bytes.subarray(split) },
  ]);
  assert.equal(report.status, "failed");
  assert.equal((reporterOutput.match(/\[candidate-page-image-state-diagnostic-safe\]/gu) ?? []).length, 1);
  assert.ok(reporterOutput.includes(`journey=${pageImageStateProjectTitle(project)} project=${project}`));
  assert.ok(reporterOutput.includes("failure_count=7 truncated=false"));
  assert.ok(reporterOutput.includes("hero_asset:old_document:not_current_src:incomplete:captured_active:1"));
  assert.ok(reporterOutput.includes("other_public_asset:same_url_ambiguous:unavailable:zero_dimensions:started_during_navigation:1"));
  assert.ok(reporterOutput.includes("invalid:destination_document:unavailable:incomplete:navigation:1"));
  assert.doesNotMatch(reporterOutput, /\[candidate-page-image-state-diagnostic\] /u);
  assert.doesNotMatch(JSON.stringify(report), /candidate-page-image-state-diagnostic/u);
}

const pageImageStateCheckpoints = [
  "home_mobile_navigation",
  "home_desktop_navigation",
  "tournament_list_navigation",
  "tournament_detail_navigation",
  "bracket_navigation",
  "home_reset_navigation",
  "tournament_link_click",
  "tournament_hard_reload",
  "admin_navigation",
];
const pageImageCheckpointEvents = pageImageStateCheckpoints.map((checkpoint) => {
  const payload = pageImageStatePayload("desktop-chromium", { checkpoint });
  if (checkpoint === "admin_navigation") {
    payload.failure_count = 1;
    payload.image_states = [{
      source_class: "rank_asset",
      document_relation: "old_document",
      current_selection: "not_current_src",
      decode_state: "incomplete",
      ownership: "started_during_navigation",
      count: 1,
    }];
  }
  return pageImageStateEvent("desktop-chromium", payload);
});
const pageImageNineLineReport = pageImageStateReport("desktop-chromium", "failed", [
  ...pageImageCheckpointEvents,
  pageImageCheckpointEvents.at(-1),
]);
assert.equal(pageImageNineLineReport.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-page-image-state-diagnostic-safe\]/gu) ?? []).length, 9);
assert.match(reporterOutput,
  /checkpoint=admin_navigation failure_count=1 truncated=false image_states=rank_asset:old_document:not_current_src:incomplete:started_during_navigation:1/u);
assert.doesNotMatch(reporterOutput, /\[candidate-page-image-state-diagnostic\] /u);
assert.doesNotMatch(JSON.stringify(pageImageNineLineReport), /candidate-page-image-state-diagnostic/u);

const pageImageStatePassedResult = pageImageStateReport(
  "desktop-chromium",
  "passed",
  [pageImageStateEvent("desktop-chromium")],
);
assert.equal(pageImageStatePassedResult.status, "passed");
assert.doesNotMatch(reporterOutput, /candidate-page-image-state-diagnostic-safe/u);
const pageImageStateRunFailureOnly = pageImageStateReport(
  "desktop-chromium",
  "passed",
  [pageImageStateEvent("desktop-chromium")],
  "failed",
);
assert.equal(pageImageStateRunFailureOnly.status, "failed");
assert.doesNotMatch(reporterOutput, /candidate-page-image-state-diagnostic-safe/u);

const maximumPageImageStates = pageImageStatePayload("desktop-chromium", {
  checkpoint: "admin_navigation",
  failure_count: 255,
  truncated: true,
  image_states: [
    {
      source_class: "other_public_asset",
      document_relation: "same_url_ambiguous",
      current_selection: "not_current_src",
      decode_state: "zero_dimensions",
      ownership: "started_during_page_close",
      count: 248,
    },
    ...["captured_active", "captured_closed", "started_during_navigation", "outside_action", "navigation", "untracked"].map((ownership) => ({
      source_class: "other_public_asset",
      document_relation: "same_url_ambiguous",
      current_selection: "not_current_src",
      decode_state: "zero_dimensions",
      ownership,
      count: 1,
    })),
    {
      source_class: "external",
      document_relation: "same_url_ambiguous",
      current_selection: "not_current_src",
      decode_state: "zero_dimensions",
      ownership: "started_during_page_close",
      count: 1,
    },
  ],
});
assert.equal(maximumPageImageStates.image_states.length, 8);
const exactLimitPageImageLine = pageImageStateLineAtBytes(maximumPageImageStates, 2048);
assert.equal(Buffer.byteLength(exactLimitPageImageLine, "utf8"), 2048);
const exactLimitPageImageReport = pageImageStateReport("desktop-chromium", "failed", [
  { title: pageImageStateProjectTitle("desktop-chromium"), chunk: exactLimitPageImageLine },
]);
assert.equal(exactLimitPageImageReport.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-page-image-state-diagnostic-safe\]/gu) ?? []).length, 1);
assert.match(reporterOutput, /checkpoint=admin_navigation failure_count=255 truncated=true/u);
assert.match(reporterOutput, /image_states=.*:248,.*:1/u);

const invalidPageImageState = (mutate) => {
  const payload = structuredClone(pageImageStatePayload());
  mutate(payload);
  return payload;
};
const invalidPageImageStateEvents = [
  { title: pageImageStateProjectTitle("desktop-chromium"), chunk: `${pageImageStatePrefix}{malformed-json}\n` },
  { title: pageImageStateProjectTitle("desktop-chromium"), chunk: `${pageImageStateLine(pageImageStatePayload()).trimEnd()}\r\n` },
  { title: pageImageStateProjectTitle("desktop-chromium"), chunk: pageImageStateLineAtBytes(pageImageStatePayload(), 2049) },
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => {
    payload.private_url = "https://private-image.local/private-token";
    payload.raw_error = "PRIVATE_IMAGE_STATE_MARKER";
  })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.project = "private-project"; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.journey = "candidate:user-workflow"; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.checkpoint = "private-checkpoint"; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.failure_count = 0; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.failure_count = 256; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.truncated = "false"; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.image_states[0].private_id = "PRIVATE_IMAGE_STATE_MARKER"; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.image_states[0].source_class = "PRIVATE_IMAGE_STATE_MARKER"; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.image_states[0].document_relation = "PRIVATE_IMAGE_STATE_MARKER"; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.image_states[0].current_selection = "PRIVATE_IMAGE_STATE_MARKER"; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.image_states[0].decode_state = "PRIVATE_IMAGE_STATE_MARKER"; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.image_states[0].ownership = "PRIVATE_IMAGE_STATE_MARKER"; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.image_states[0].count = 0; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.image_states[0].count = 256; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.image_states[0].count = 1.5; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.image_states.pop(); })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.image_states.push({ ...payload.image_states.at(-1), count: 1 }); payload.failure_count += 1; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => { payload.failure_count = 6; })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => {
    payload.truncated = true;
    payload.failure_count = 6;
  })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => {
    payload.truncated = true;
    payload.failure_count = 1;
  })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => {
    payload.image_states = Array(9).fill(payload.image_states[0]);
    payload.failure_count = 9;
    payload.truncated = false;
  })),
  pageImageStateEvent("desktop-chromium", invalidPageImageState((payload) => {
    payload.image_states[1] = { ...payload.image_states[0] };
  })),
  {
    title: "candidate:public-content-rendering@desktop-chromium",
    chunk: pageImageStateLine(pageImageStatePayload()),
  },
  {
    title: pageImageStateProjectTitle("desktop-chromium"),
    chunk: pageImageStateLine(pageImageStatePayload("pixel-5-chromium")),
  },
  {
    title: "candidate:anonymous-public-routes@private-project",
    chunk: pageImageStateLine(pageImageStatePayload("private-project")),
  },
];
for (const invalidEvent of invalidPageImageStateEvents) {
  const rejectedPageImage = pageImageStateReport("desktop-chromium", "failed", [invalidEvent]);
  assert.equal(rejectedPageImage.status, "failed");
  assert.equal((reporterOutput.match(/\[candidate-page-image-state-diagnostic-safe\]/gu) ?? []).length, 0);
  assert.doesNotMatch(reporterOutput,
    /candidate-page-image-state-diagnostic\] |private-image\.local|private-token|PRIVATE_IMAGE_STATE_MARKER/u);
  assert.doesNotMatch(JSON.stringify(rejectedPageImage),
    /candidate-page-image-state-diagnostic|private-image\.local|private-token|PRIVATE_IMAGE_STATE_MARKER/u);
}

const failures = [
  { message: "browserType.launch: Executable doesn't exist at /private/browser/path", family: "browsermissing", stage: "browser_startup" },
  { message: "Host system is missing dependencies to run browsers: libprivate.so.1", family: "dependency", stage: "browser_startup" },
  { message: "browserType.launch: Failed to launch browser process", family: "launch", stage: "browser_startup" },
  { message: "page.goto: net::ERR_CERT_AUTHORITY_INVALID at https://candidate.local.test:8443/private?session=secret-token", family: "tls", stage: "page_navigation" },
  { message: "page.goto: net::ERR_NAME_NOT_RESOLVED at candidate.local.test", family: "dns", stage: "page_navigation" },
  { message: "page.goto: net::ERR_CONNECTION_REFUSED", family: "connection_refused", stage: "page_navigation" },
  { message: "page.goto: Timeout 15000ms exceeded", family: "timeout", stage: "page_navigation" },
  {
    message: "Error: expect(evidence.policyRequestFailureCount).toBe(0)\nExpected: 0\nReceived: 1",
    stack: "at settleCandidatePageImages (candidate-acceptance.spec.ts)\nat withCandidatePublicPageNavigation (candidate-acceptance.spec.ts)\nat candidate:anonymous-public-routes navigation",
    family: "assertion",
    stage: "assertion",
  },
  { message: "Playwright project configuration has an invalid baseURL", family: "config", stage: "configuration" },
  { message: "opaque failure with cookie=secret-cookie-value", family: "other", stage: "test_execution" },
];
const diagnosed = captureReport(allPassed.map((result, index) => ({
  ...result,
  status: "failed",
  errors: [{
    message: failures[index].message,
    stack: failures[index].stack ?? `Error\n at private path: ${failures[index].message}`,
    ...(index === 2 ? {
      cause: {
        message: "Chromium sandboxing failed! private-sandbox-marker",
        stack: "Error\n at /private/sandbox/source",
      },
    } : {}),
    ...(index === 3 ? {
      location: {
        file: path.resolve(__dirname, "other", "candidate-acceptance.spec.ts"),
        line: 123,
        column: 9,
      },
    } : {}),
    ...(index === 7 ? {
      location: { file: candidateSourceFile, line: 123, column: 9 },
    } : {}),
  }],
})));
assert.equal(diagnosed.status, "failed");
assert.deepEqual(diagnosed.test_counts, { total: 10, passed: 0, failed: 10, skipped: 0, flaky: 0 });
for (const [index, failure] of failures.entries()) {
  assert.ok(reporterOutput.includes(`journey=${required[index]} stage=${failure.stage} family=${failure.family}`));
}
assert.ok(reporterOutput.includes("launch_reason=sandbox_denied"));
assert.ok(reporterOutput.includes("launch_reason=executable_missing"));
assert.ok(reporterOutput.includes("launch_reason=host_dependencies_missing"));
assert.ok(reporterOutput.includes("source=candidate-acceptance.spec.ts:123:9"));
assert.equal((reporterOutput.match(/candidate-qa-failure:/gu) ?? []).length, 10);
assert.doesNotMatch(reporterOutput, /secret-token|secret-cookie-value|private content|https:\/\/|<div/u);
assert.doesNotMatch(reporterOutput, /private-sandbox-marker/u);
assert.doesNotMatch(reporterOutput, /\/private\//u);
assert.doesNotMatch(JSON.stringify(diagnosed), /secret-token|secret-cookie-value|private content|candidate\.local\.test|<div/u);
assert.doesNotMatch(JSON.stringify(diagnosed), /private-sandbox-marker/u);

const outOfRangeLocation = captureReport(allPassed.map((result, index) => index === 7 ? {
  ...result,
  status: "failed",
  errors: [{
    message: "Error: expect(locator).toBeVisible() failed: private content",
    location: { file: candidateSourceFile, line: 10001, column: 9 },
  }],
} : result));
assert.equal(outOfRangeLocation.status, "failed");
assert.doesNotMatch(reporterOutput, /source=|candidate-acceptance\.spec\.ts/u);
assert.doesNotMatch(reporterOutput, /\/private\/|private content/u);

let deepCause = { message: "No usable sandbox! private-deep-cause" };
for (let depth = 0; depth < 4; depth += 1) deepCause = { message: `bounded cause ${depth}`, cause: deepCause };
const boundedCause = captureReport(allPassed.map((result, index) => index === 0 ? {
  ...result,
  status: "failed",
  errors: [{ message: "browserType.launch failed", cause: deepCause }],
} : result));
assert.equal(boundedCause.status, "failed");
assert.ok(reporterOutput.includes("launch_reason=unclassified"));
assert.doesNotMatch(reporterOutput, /No usable sandbox|private-deep-cause|bounded cause/u);

const failureReport = (result) => captureReport(allPassed.map((entry, index) => (
  index === 0 ? { ...entry, ...result } : entry
)));
const cleanupFailure = failureReport({
  status: "failed",
  errors: [{ name: "Error", message: "Candidate user workflow cleanup failed." }],
});
assert.equal(cleanupFailure.status, "failed");
assert.match(reporterOutput,
  /journey=candidate:artifact-identity@desktop-chromium stage=test_execution family=other status=failed error_count=1 error_count_truncated=false error_class=error reason=cleanup_failure/u);

const timedOutWithoutDetail = failureReport({ status: "timedOut", errors: [] });
assert.equal(timedOutWithoutDetail.status, "failed");
assert.match(reporterOutput,
  /stage=test_execution family=other status=timedOut error_count=0 error_count_truncated=false error_class=unavailable reason=timeout/u);

const interruptedWorker = failureReport({
  status: "interrupted",
  errors: [{ name: "WorkerError", message: "Worker process exited unexpectedly (code=1, signal=null)" }],
});
assert.equal(interruptedWorker.status, "failed");
assert.match(reporterOutput,
  /status=interrupted error_count=1 error_count_truncated=false error_class=other reason=worker_exit/u);

const noErrorDetail = failureReport({ status: "failed", errors: [{}] });
assert.match(reporterOutput,
  /status=failed error_count=1 error_count_truncated=false error_class=unavailable reason=no_error_detail/u);

const jsonParseFailure = failureReport({
  status: "failed",
  errors: [{ name: "SyntaxError", message: "Unexpected end of JSON input" }],
});
assert.equal(jsonParseFailure.status, "failed");
assert.match(reporterOutput, /error_class=other reason=json_parse/u);

const cappedErrorCount = failureReport({
  status: "failed",
  errors: Array.from({ length: 6 }, () => ({
    name: "PRIVATE_ERROR_CLASS",
    message: "https://private.invalid/path?token=PRIVATE_ERROR_TOKEN",
  })),
});
assert.equal(cappedErrorCount.status, "failed");
assert.match(reporterOutput,
  /status=failed error_count=4 error_count_truncated=true error_class=other reason=other/u);
assert.doesNotMatch(reporterOutput, /PRIVATE_ERROR_CLASS|PRIVATE_ERROR_TOKEN|private\.invalid|https:\/\//u);
assert.doesNotMatch(JSON.stringify(cappedErrorCount), /PRIVATE_ERROR_CLASS|PRIVATE_ERROR_TOKEN|private\.invalid/u);

const errorClassCases = [
  ["TimeoutError", "timeout"],
  ["AssertionError", "assertion"],
  ["TestError", "test_error"],
  ["PlaywrightError", "playwright_error"],
  ["Error", "error"],
];
const errorClassesReport = captureReport(allPassed.map((entry, index) => {
  const errorClassCase = errorClassCases[index];
  return errorClassCase ? {
    ...entry,
    status: "failed",
    errors: [{ name: errorClassCase[0], message: "private error class fixture" }],
  } : entry;
}));
assert.equal(errorClassesReport.status, "failed");
for (const [index, [, errorClassName]] of errorClassCases.entries()) {
  assert.match(reporterOutput,
    new RegExp(`journey=${required[index]} .*error_class=${errorClassName} reason=`, "u"));
}
assert.doesNotMatch(reporterOutput, /private error class fixture|TimeoutError|AssertionError|TestError|PlaywrightError/u);

const closureCases = [
  [{ name: "TargetClosedError", message: "Target page, context or browser has been closed" }, "target_closed"],
  [{ name: "Error", message: "Page has been closed" }, "page_closed"],
  [{ name: "Error", message: "Browser has been closed" }, "browser_closed"],
];
const closureReport = captureReport(allPassed.map((entry, index) => {
  const closureCase = closureCases[index];
  return closureCase ? { ...entry, status: "failed", errors: [closureCase[0]] } : entry;
}));
assert.equal(closureReport.status, "failed");
for (const [index, [, reason]] of closureCases.entries()) {
  assert.match(reporterOutput, new RegExp(`journey=${required[index]} .*reason=${reason}`, "u"));
}
assert.doesNotMatch(reporterOutput, /TargetClosedError|Target page, context or browser has been closed|Page has been closed|Browser has been closed/u);

const unexpectedTest = captureReport([
  ...allPassed.map((result) => ({ ...result, status: "failed" })),
  { title: "private-extra-title@private-project", status: "failed" },
]);
assert.equal(unexpectedTest.status, "failed");
assert.deepEqual(unexpectedTest.test_counts, { total: 11, passed: 0, failed: 11, skipped: 0, flaky: 0 });
assert.equal((reporterOutput.match(/candidate-qa-failure:/gu) ?? []).length, 10);
assert.match(reporterOutput, /unexpected_test_ids=true/u);
assert.doesNotMatch(reporterOutput, /private-extra-title|private-project/u);

const cspProbeDiagnosticPrefix = "[candidate-csp-probe-diagnostic] ";
const cspProbeTitle = "candidate:public-content-rendering@desktop-chromium";
const cspProbePayload = (overrides = {}) => ({
  project: "desktop-chromium",
  journey: "candidate:public-content-rendering",
  checkpoint: "negative_probes",
  document_csp_present: true,
  document_csp_policy: "expected",
  before_count: 2,
  after_count: 5,
  delta_count: 3,
  event_count: 3,
  events_truncated: false,
  events: [
    { directive: "script", disposition: "enforce", blocked_uri: "inline" },
    { directive: "image", disposition: "enforce", blocked_uri: "probe_image" },
    { directive: "connect", disposition: "enforce", blocked_uri: "probe_fetch" },
  ],
  inline_executed: false,
  nonce_control_executed: true,
  image_route_hit_count: 1,
  image_route_abort_count: 1,
  fetch_route_hit_count: 1,
  fetch_route_abort_count: 1,
  ...overrides,
});
const cspProbeLine = (payload = cspProbePayload()) => `${cspProbeDiagnosticPrefix}${JSON.stringify(payload)}\n`;
const cspProbeEvent = (payload, title = cspProbeTitle) => ({ title, chunk: cspProbeLine(payload) });
const cspFailureReport = (status, events = [cspProbeEvent(cspProbePayload())]) => captureReport(
  allPassed.map((entry) => entry.title === cspProbeTitle ? { ...entry, status } : entry),
  "passed",
  events,
);
const cspFailure = cspFailureReport("timedOut", [
  { title: cspProbeTitle, chunk: Buffer.from(cspProbeLine().slice(0, 100)) },
  { title: cspProbeTitle, chunk: Buffer.from(cspProbeLine().slice(100)) },
  cspProbeEvent(cspProbePayload()),
]);
assert.equal(cspFailure.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-csp-probe-diagnostic-safe\]/gu) ?? []).length, 1);
assert.ok(reporterOutput.includes(
  "[candidate-csp-probe-diagnostic-safe] journey=candidate:public-content-rendering@desktop-chromium"
  + " project=desktop-chromium checkpoint=negative_probes document_csp_present=true"
  + " document_csp_policy=expected before_count=2 after_count=5"
  + " delta_count=3 event_count=3 events_truncated=false"
  + " events=script:enforce:inline,image:enforce:probe_image,connect:enforce:probe_fetch"
  + " inline_executed=false nonce_control_executed=true"
  + " image_route_hits=1 image_route_aborts=1 fetch_route_hits=1 fetch_route_aborts=1\n",
));
assert.doesNotMatch(reporterOutput, /candidate-csp-probe-diagnostic\] /u);

const cspInlineFailure = cspFailureReport("failed", [cspProbeEvent(cspProbePayload({
  before_count: 2,
  after_count: 4,
  delta_count: 2,
  event_count: 2,
  events: [
    { directive: "script", disposition: "enforce", blocked_uri: "inline" },
    { directive: "image", disposition: "enforce", blocked_uri: "other" },
  ],
  inline_executed: true,
  nonce_control_executed: false,
  image_route_hit_count: 2,
  image_route_abort_count: 1,
  fetch_route_hit_count: 0,
  fetch_route_abort_count: 0,
}))]);
assert.equal(cspInlineFailure.status, "failed");
assert.match(reporterOutput,
  /delta_count=2 event_count=2 events_truncated=false events=script:enforce:inline,image:enforce:other inline_executed=true nonce_control_executed=false image_route_hits=2 image_route_aborts=1 fetch_route_hits=0 fetch_route_aborts=0/u);

const cspNonceControlFailure = cspFailureReport("failed", [cspProbeEvent(cspProbePayload({
  before_count: 5,
  after_count: 5,
  delta_count: 0,
  event_count: 0,
  events: [],
  inline_executed: false,
  nonce_control_executed: false,
  image_route_hit_count: 0,
  image_route_abort_count: 0,
  fetch_route_hit_count: 0,
  fetch_route_abort_count: 0,
}))]);
assert.equal(cspNonceControlFailure.status, "failed");
assert.match(reporterOutput, /event_count=0 events_truncated=false events=none inline_executed=false nonce_control_executed=false/u);

const cspPass = cspFailureReport("passed");
assert.equal(cspPass.status, "passed");
assert.doesNotMatch(reporterOutput, /candidate-csp-probe-diagnostic-safe/u);

const cspDocumentHeaderPayload = cspProbePayload({
  checkpoint: "document_header",
  document_csp_present: false,
  document_csp_policy: "missing",
  before_count: 7,
  after_count: 7,
  delta_count: 0,
  event_count: 0,
  events_truncated: false,
  events: [],
  inline_executed: "unavailable",
  nonce_control_executed: "unavailable",
  image_route_hit_count: 0,
  image_route_abort_count: 0,
  fetch_route_hit_count: 0,
  fetch_route_abort_count: 0,
});
const cspDocumentHeader = cspFailureReport("failed", [cspProbeEvent(cspDocumentHeaderPayload)]);
assert.equal(cspDocumentHeader.status, "failed");
assert.match(reporterOutput,
  /checkpoint=document_header document_csp_present=false document_csp_policy=missing before_count=7 after_count=7 delta_count=0 event_count=0 events_truncated=false events=none inline_executed=unavailable nonce_control_executed=unavailable/u);

const cspDocumentHeaderMismatch = cspFailureReport("failed", [cspProbeEvent(cspProbePayload({
  checkpoint: "document_header",
  document_csp_present: true,
  document_csp_policy: "mismatch",
  before_count: 3,
  after_count: 3,
  delta_count: 0,
  event_count: 0,
  events_truncated: false,
  events: [],
  inline_executed: "unavailable",
  nonce_control_executed: "unavailable",
}))]);
assert.equal(cspDocumentHeaderMismatch.status, "failed");
assert.match(reporterOutput, /document_csp_present=true document_csp_policy=mismatch/u);

const cspManyEvents = Array.from({ length: 8 }, (_, index) => ({
  directive: index % 2 === 0 ? "script" : "connect",
  disposition: "report",
  blocked_uri: index % 2 === 0 ? "inline" : "probe_fetch",
}));
const cspTruncatedPayload = cspProbePayload({
  before_count: 0,
  after_count: 9,
  delta_count: 9,
  event_count: 9,
  events_truncated: true,
  events: cspManyEvents,
  inline_executed: "unavailable",
  nonce_control_executed: "unavailable",
  image_route_hit_count: 255,
  image_route_abort_count: 255,
  fetch_route_hit_count: 255,
  fetch_route_abort_count: 255,
});
const cspTruncated = cspFailureReport("interrupted", [cspProbeEvent(cspTruncatedPayload)]);
assert.equal(cspTruncated.status, "failed");
assert.ok(reporterOutput.includes(
  `delta_count=9 event_count=9 events_truncated=true events=${cspManyEvents
    .map((event) => `${event.directive}:${event.disposition}:${event.blocked_uri}`).join(",")}`
  + " inline_executed=unavailable nonce_control_executed=unavailable"
  + " image_route_hits=255 image_route_aborts=255 fetch_route_hits=255 fetch_route_aborts=255",
));

const invalidCspProbe = (mutate) => {
  const payload = structuredClone(cspProbePayload());
  mutate(payload);
  return payload;
};
const invalidCspEvents = [
  cspProbeEvent(invalidCspProbe((payload) => { payload.private_error = "PRIVATE_CSP_MARKER"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.project = "private-project"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.journey = "candidate:user-workflow"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.checkpoint = "private-checkpoint"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.document_csp_present = "yes"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.document_csp_policy = "PRIVATE_CSP_MARKER"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.document_csp_policy = "missing"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.after_count = 1; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.delta_count = 2; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.event_count = 2; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.events_truncated = true; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.events[0].directive = "PRIVATE_CSP_MARKER"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.events[0].blocked_uri = "https://private.invalid/PRIVATE_CSP_MARKER"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.events[0].private_header = "PRIVATE_CSP_MARKER"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.inline_executed = "PRIVATE_CSP_MARKER"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.nonce_control_executed = "PRIVATE_CSP_MARKER"; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.image_route_abort_count = 2; })),
  cspProbeEvent(invalidCspProbe((payload) => { payload.fetch_route_hit_count = 256; })),
  cspProbeEvent(cspProbePayload(), "private-extra-title@private-project"),
  {
    title: cspProbeTitle,
    chunk: `${cspProbeLine().trimEnd()}${" ".repeat(1600)}\n`,
  },
  { title: cspProbeTitle, chunk: `${cspProbeLine().trimEnd()}\r\n` },
];
for (const invalidEvent of invalidCspEvents) {
  const rejectedCspProbe = cspFailureReport("failed", [invalidEvent]);
  assert.equal(rejectedCspProbe.status, "failed");
  assert.equal((reporterOutput.match(/\[candidate-csp-probe-diagnostic-safe\]/gu) ?? []).length, 0);
  assert.doesNotMatch(reporterOutput, /candidate-csp-probe-diagnostic\] |PRIVATE_CSP_MARKER|private\.invalid|private-project|private-extra-title/u);
  assert.doesNotMatch(JSON.stringify(rejectedCspProbe), /candidate-csp-probe-diagnostic|PRIVATE_CSP_MARKER|private\.invalid/u);
}

const policyStateDiagnosticPrefix = "[candidate-policy-state-diagnostic] ";
const policyStateTitle = "candidate:anonymous-public-routes@desktop-chromium";
const policyStatePayload = (overrides = {}) => ({
  project: "desktop-chromium",
  journey: "candidate:anonymous-public-routes",
  checkpoint: "assert_policy",
  external_origin_count: 1,
  failed_local_count: 2,
  page_error_count: 2,
  console_error_count: 3,
  csp_violation_count: 4,
  console_truncated: false,
  console_errors: [
    { category: "csp", family: "unavailable", http_status: "unavailable", count: 1 },
    { category: "resource_http", family: "content_api", http_status: 503, count: 2 },
  ],
  page_errors: [
    { error_class: "type_error", count: 1 },
    { error_class: "reference_error", count: 1 },
  ],
  page_truncated: false,
  page_error_failure: null,
  ...overrides,
  page_error_details: overrides.page_error_details ?? (overrides.page_errors
    ? overrides.page_errors.map((entry) => ({
      error_name: entry.error_class,
      react_error_code: "none",
      navigation_checkpoint: "none",
      route_family: "unknown",
      source_family: "unknown",
      source_line: "unavailable",
      source_column: "unavailable",
      source_asset_sha256: "unavailable",
      count: entry.count,
    }))
    : [
      {
        error_name: "type_error",
        react_error_code: 418,
        navigation_checkpoint: "none",
        route_family: "home",
        source_family: "next_static",
        source_line: 12345,
        source_column: 67,
        source_asset_sha256: "a".repeat(64),
        count: 1,
      },
      {
        error_name: "reference_error",
        react_error_code: "none",
        navigation_checkpoint: "none",
        route_family: "home",
        source_family: "unknown",
        source_line: "unavailable",
        source_column: "unavailable",
        source_asset_sha256: "unavailable",
        count: 1,
      },
    ]),
});
const policyStatePayloadFor = (journey, project, overrides = {}) => policyStatePayload({
  project,
  journey,
  ...overrides,
});
const policyStateLine = (payload = policyStatePayload()) => (
  `${policyStateDiagnosticPrefix}${JSON.stringify(payload)}\n`
);
const policyStateLineAtBytes = (payload, byteLength) => {
  const line = policyStateLine(payload);
  const padding = byteLength - Buffer.byteLength(line, "utf8");
  assert.ok(padding >= 0);
  return `${line.slice(0, -1)}${" ".repeat(padding)}\n`;
};
const policyStateEvent = (payload, title = policyStateTitle) => ({ title, chunk: policyStateLine(payload) });
const policyStateFailureReport = (title, status, events = [policyStateEvent(policyStatePayload(), title)]) => captureReport(
  allPassed.map((entry) => entry.title === title ? { ...entry, status } : entry),
  "passed",
  events,
);
const policyStateFailure = policyStateFailureReport(policyStateTitle, "failed", [
  { title: policyStateTitle, chunk: tournamentListRscFailureLine() },
  { title: policyStateTitle, chunk: Buffer.from(`PRIVATE_POLICY_MARKER\n\n${policyStateLine().slice(0, 14)}`) },
  { title: policyStateTitle, chunk: Buffer.from(policyStateLine().slice(14, 83)) },
  { title: policyStateTitle, chunk: Buffer.from(policyStateLine().slice(83)) },
  policyStateEvent(policyStatePayload(), policyStateTitle),
  policyStateEvent(policyStatePayload(), policyStateTitle),
]);
assert.equal(policyStateFailure.status, "failed");
assert.match(reporterOutput, /\[candidate-tournament-list-rsc-failure-safe\]/u);
assert.doesNotMatch(reporterOutput, /PRIVATE_POLICY_MARKER|candidate-policy-state-diagnostic-rejected-safe/u,
  "other diagnostics and worker output cannot consume either policy-state slot");
assert.deepEqual(policyStateFailure.test_counts, { total: 10, passed: 9, failed: 1, skipped: 0, flaky: 0 });
assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\]/gu) ?? []).length, 2);
assert.ok(reporterOutput.includes(
  "[candidate-policy-state-diagnostic-safe] journey=candidate:anonymous-public-routes@desktop-chromium"
  + " project=desktop-chromium checkpoint=assert_policy external_origin_count=1 failed_local_count=2"
  + " page_error_count=2 console_error_count=3 csp_violation_count=4"
  + " console_truncated=false console_errors=csp:unavailable:unavailable:1,resource_http:content_api:503:2"
  + " page_truncated=false page_errors=type_error:1,reference_error:1"
  + " page_error_details=type_error:418:none:home:next_static:12345:67:" + "a".repeat(64) + ":1"
  + ",reference_error:none:none:home:unknown:unavailable:unavailable:unavailable:1\n",
));
assert.doesNotMatch(reporterOutput, /candidate-policy-state-diagnostic\] /u);

const webkitPolicyTitle = "candidate:anonymous-public-routes@iphone-13-webkit";
const webkitPolicyPayload = (failure = {}) => policyStatePayloadFor("candidate:anonymous-public-routes", "iphone-13-webkit", {
  external_origin_count: 0,
  failed_local_count: 0,
  page_error_count: 2,
  page_errors: [{ error_class: "other", count: 2 }],
  page_error_details: [{
    error_name: "other",
    react_error_code: "none",
    navigation_checkpoint: "home_reset_navigation",
    route_family: "not_applicable",
    source_family: "next_static",
    source_line: 1,
    source_column: 32511,
    source_asset_sha256: "d020c3c73a16644ca9b5c5112d182814795d570fb36e4813358f7b80448e736d",
    count: 2,
  }],
  page_error_failure: {
    name: "WebKitNetworkError",
    message: "Load failed https://private.invalid/path?token=PRIVATE_TOKEN user@example.test Bearer PRIVATE_BEARER cookie=PRIVATE_COOKIE eyJabc.eyJdef.sig 0123456789abcdef0123456789abcdef",
    stack: ["/_next/static/chunks/2ac5b3y8enzkq.js:1:32511"],
    nearby_requests: [
      {
        ordinal: 1,
        route: "other_local",
        age_at_error_ms: 20000,
        page_relation: "same_page",
        same_origin: true,
        checkpoint: "home_reset_navigation",
        checkpoint_at_error: "home_reset_navigation",
        departure_action: "navigation",
        departure_result: "active",
        action_at_error: "navigation",
        departure_result_at_error: "active",
        method: "GET",
        resource_type: "fetch",
        is_navigation: false,
        frame_relation: "main_frame",
        rsc_header_present: true,
        prefetch_header_present: true,
        segment_prefetch_header_present: false,
        state_tree_header_present: true,
        pending_at_error: true,
        outcome_at_error: "pending",
        outcome: "request_failed",
        http_status: "unavailable",
        failure_code: "aborted",
        ownership: "started_during_navigation",
      },
      {
        ordinal: 2,
        route: "other_local",
        age_at_error_ms: 1100,
        page_relation: "same_page",
        same_origin: true,
        checkpoint: "home_reset_navigation",
        checkpoint_at_error: "home_reset_navigation",
        departure_action: "navigation",
        departure_result: "active",
        action_at_error: "navigation",
        departure_result_at_error: "active",
        method: "GET",
        resource_type: "fetch",
        is_navigation: false,
        frame_relation: "main_frame",
        rsc_header_present: true,
        prefetch_header_present: false,
        segment_prefetch_header_present: true,
        state_tree_header_present: true,
        pending_at_error: false,
        outcome_at_error: "finished",
        outcome: "finished",
        http_status: 200,
        failure_code: "none",
        ownership: "not_applicable",
      },
    ],
    nearby_requests_truncated: false,
    ...failure,
  },
});
const webkitPolicyFailure = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(webkitPolicyPayload(), webkitPolicyTitle),
]);
assert.equal(webkitPolicyFailure.status, "failed");
assert.ok(reporterOutput.includes(
  "page_error_failure_name=WebKitNetworkError"
  + " page_error_failure_message=\"Load failed [url] [email] Bearer [redacted] cookie=[redacted] [jwt] [opaque]\""
  + " page_error_failure_stack=/_next/static/chunks/2ac5b3y8enzkq.js:1:32511",
));
assert.ok(reporterOutput.includes(
  "page_error_request_temporal_only=truncated=false,1:other_local:age_ms=20000:page=same_page:"
  + "checkpoint=home_reset_navigation>home_reset_navigation:action=navigation>navigation:"
  + "result=active>active:GET:fetch:nav=false:frame=main_frame:rsc=true:prefetch=true:segment=false:state=true:"
  + "pending_at_error=true:outcome_at_error=pending:outcome=request_failed:http=unavailable:"
  + "failure=aborted:ownership=started_during_navigation|2:other_local:age_ms=1100:page=same_page:"
  + "checkpoint=home_reset_navigation>home_reset_navigation",
));
assert.doesNotMatch(reporterOutput, /private\.invalid|PRIVATE_TOKEN|PRIVATE_BEARER|PRIVATE_COOKIE|user@example\.test|eyJabc|0123456789abcdef0123456789abcdef/u);

const actualNearbyRequestProducer = loadCandidateAcceptanceFunction(
  "candidatePageErrorRequestsAtError",
  "recordCandidatePolicyPageError",
);
const actualPageErrorFailureSerializer = loadCandidateAcceptanceFunction(
  "candidatePolicyPageErrorFailureDiagnostic",
  "candidateWorkflowErrorClass",
);
const wrappedPage = {};
const wrappedRequestLedger = Array.from({ length: 16 }, (_, index) => {
  const startedAtMs = index * 10;
  return {
    request: {},
    page: wrappedPage,
    ordinal: index + 2,
    route: "other_local",
    startedAtMs,
    completedAtMs: startedAtMs + 5,
    checkpoint: "home_reset_navigation",
    departureAction: "navigation",
    departureResult: "active",
    method: "GET",
    resourceType: "fetch",
    isNavigation: false,
    frameRelation: "main_frame",
    rscHeaderPresent: true,
    prefetchHeaderPresent: true,
    segmentPrefetchHeaderPresent: false,
    stateTreeHeaderPresent: true,
    outcome: "finished",
    httpStatus: "unavailable",
    failureCode: "none",
    ownership: "not_applicable",
  };
});
const actualNearby = actualNearbyRequestProducer({
  pageErrorRequests: wrappedRequestLedger,
  activePageImageNavigation: new Map(),
  activeDeparturesByPage: new Map(),
}, wrappedPage, 1000);
assert.deepEqual(wrappedRequestLedger.map((request) => request.ordinal), Array.from({ length: 16 }, (_, index) => index + 2));
assert.deepEqual(actualNearby.requests.map((correlation) => correlation.request.ordinal), [17, 16, 15, 14]);
const wrappedSerializedFailure = actualPageErrorFailureSerializer({
  name: "WebKitNetworkError",
  message: "Load failed",
  stack: [],
  nearbyRequests: actualNearby.requests,
  nearbyRequestsTruncated: actualNearby.truncated,
});
assert.deepEqual(wrappedSerializedFailure.nearby_requests.map((request) => request.ordinal), [1, 2, 3, 4]);
const wrappedOrdinalPayload = webkitPolicyPayload();
wrappedOrdinalPayload.page_error_failure = wrappedSerializedFailure;
const wrappedOrdinalReport = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(wrappedOrdinalPayload, webkitPolicyTitle),
]);
assert.equal(wrappedOrdinalReport.status, "failed");
assert.equal(wrappedOrdinalReport.test_counts.failed, 1);
assert.ok(reporterOutput.includes("page_error_request_temporal_only=truncated=true,1:other_local:"));
assert.ok(reporterOutput.includes("|2:other_local:"));
assert.doesNotMatch(reporterOutput, /candidate-policy-state-diagnostic-rejected-safe.*reason=request_ordinal/u);

const homeFetchRequest = {
  ...webkitPolicyPayload().page_error_failure.nearby_requests[0],
  ordinal: 3,
  route: "home",
  resource_type: "fetch",
  rsc_header_present: false,
  prefetch_header_present: false,
  segment_prefetch_header_present: false,
  state_tree_header_present: false,
  age_at_error_ms: 20_000,
};
const homeFetchFailure = webkitPolicyPayload({ nearby_requests: [homeFetchRequest] });
const homeFetchReport = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(homeFetchFailure, webkitPolicyTitle),
]);
assert.equal(homeFetchReport.status, "failed");
assert.ok(reporterOutput.includes(
  "page_error_request_temporal_only=truncated=false,3:home:age_ms=20000:page=same_page:"
  + "checkpoint=home_reset_navigation>home_reset_navigation:action=navigation>navigation:"
  + "result=active>active:GET:fetch:nav=false:frame=main_frame:rsc=false:prefetch=false:segment=false:state=false:"
  + "pending_at_error=true:outcome_at_error=pending:outcome=request_failed:http=unavailable:"
  + "failure=aborted:ownership=started_during_navigation",
));
assert.doesNotMatch(reporterOutput, /private\.invalid|PRIVATE_TOKEN|PRIVATE_BEARER|PRIVATE_COOKIE|user@example\.test|eyJabc|0123456789abcdef0123456789abcdef/u);

const maxPageErrorRequests = webkitPolicyPayload().page_error_failure.nearby_requests;
const maxPolicyFailurePayload = policyStatePayloadFor("candidate:anonymous-public-routes", "iphone-13-webkit", {
  external_origin_count: 255,
  failed_local_count: 255,
  page_error_count: 4,
  console_error_count: 6,
  csp_violation_count: 255,
  console_errors: ["csp", "resource_http", "next_rsc_fallback", "hydration", "network", "other"].map((category) => ({
    category,
    family: "unavailable",
    http_status: "unavailable",
    count: 1,
  })),
  page_errors: ["syntax_error", "type_error", "reference_error", "range_error"].map((error_class) => ({
    error_class,
    count: 1,
  })),
  page_error_failure: {
    name: "WebKitNetworkError",
    message: `${"\u0000".repeat(2046)}🧪`,
    stack: Array.from({ length: 4 }, () => "/_next/static/chunks/2ac5b3y8enzkq.js:1:32511"),
    nearby_requests: Array.from({ length: 4 }, (_, index) => ({
      ...maxPageErrorRequests[index % maxPageErrorRequests.length],
      ordinal: index + 1,
      age_at_error_ms: 20000 + index,
    })),
    nearby_requests_truncated: true,
  },
});
const maxPolicyLine = policyStateLine(maxPolicyFailurePayload);
assert.ok(Buffer.byteLength(maxPolicyLine, "utf8") <= 24576);
assert.ok(Buffer.byteLength(maxPolicyLine, "utf8") > 15000);
const maxPolicyReport = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(maxPolicyFailurePayload, webkitPolicyTitle),
]);
assert.equal(maxPolicyReport.status, "failed");
assert.ok(reporterOutput.includes("page_error_failure_name=WebKitNetworkError"));
assert.ok(reporterOutput.includes("page_error_failure_message="));
assert.ok(reporterOutput.includes("page_error_failure_stack=/_next/static/chunks/2ac5b3y8enzkq.js:1:32511"));
assert.ok(reporterOutput.includes("page_error_request_temporal_only=truncated=true,"));
assert.doesNotMatch(reporterOutput, /\u0000|candidate-policy-state-diagnostic\] |\[candidate-policy-state-diagnostic-rejected-safe\]/u);

const invalidRequestContextReport = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(webkitPolicyPayload({
    nearby_requests: [{
      ...webkitPolicyPayload().page_error_failure.nearby_requests[0],
      url: "https://candidate.local.test/terms?_rsc=PRIVATE_RSC_QUERY",
    }],
  }), webkitPolicyTitle),
]);
assert.equal(invalidRequestContextReport.status, "failed");
assert.doesNotMatch(reporterOutput, /\[candidate-policy-state-diagnostic-safe\]/u);
assert.ok(reporterOutput.includes(
  "[candidate-policy-state-diagnostic-rejected-safe] journey=candidate:anonymous-public-routes@iphone-13-webkit"
  + " project=iphone-13-webkit reason=request_fields page_error_class=other"
  + " error_name=WebKitNetworkError step=home_reset_navigation",
));
assert.doesNotMatch(reporterOutput, /candidate\.local\.test|PRIVATE_RSC_QUERY|_rsc/u);

const invalidRequestRouteReport = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(webkitPolicyPayload({ nearby_requests: [{
    ...webkitPolicyPayload().page_error_failure.nearby_requests[0],
    route: "private-route-family",
  }] }), webkitPolicyTitle),
]);
assert.equal(invalidRequestRouteReport.status, "failed");
assert.ok(reporterOutput.includes(
  "reason=request_route page_error_class=other error_name=WebKitNetworkError step=home_reset_navigation",
));
assert.doesNotMatch(reporterOutput, /private-route-family/u);

const outOfRangeRequestOrdinalReport = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(webkitPolicyPayload({ nearby_requests: [{
    ...webkitPolicyPayload().page_error_failure.nearby_requests[0],
    ordinal: 17,
  }] }), webkitPolicyTitle),
]);
assert.equal(outOfRangeRequestOrdinalReport.status, "failed");
assert.ok(reporterOutput.includes("reason=request_ordinal page_error_class=other error_name=WebKitNetworkError step=home_reset_navigation"));

const sparseWebkitFailure = webkitPolicyPayload({
  name: "TypeError",
  message: "",
  stack: [],
  nearby_requests: [],
  nearby_requests_truncated: false,
});
const sparseWebkitFailureReport = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(sparseWebkitFailure, webkitPolicyTitle),
]);
assert.equal(sparseWebkitFailureReport.status, "failed");
assert.ok(reporterOutput.includes("[candidate-policy-state-diagnostic-safe]"));
assert.ok(reporterOutput.includes("page_error_failure_name=TypeError"));
assert.doesNotMatch(reporterOutput, /\[candidate-policy-state-diagnostic-rejected-safe\]/u);
assert.equal(sparseWebkitFailureReport.test_counts.failed, 1);

const oversizedPolicyReport = policyStateFailureReport(webkitPolicyTitle, "failed", [
  {
    title: webkitPolicyTitle,
    chunk: policyStateLineAtBytes(
      policyStatePayloadFor("candidate:anonymous-public-routes", "iphone-13-webkit"),
      24577,
    ),
  },
]);
assert.equal(oversizedPolicyReport.status, "failed");
assert.ok(reporterOutput.includes("[candidate-policy-state-diagnostic-rejected-safe] journey=candidate:anonymous-public-routes@iphone-13-webkit project=iphone-13-webkit reason=oversize"));
assert.doesNotMatch(reporterOutput, /\[candidate-policy-state-diagnostic\] |private-extra-title|PRIVATE_POLICY_MARKER/u);

const rscQueryFailure = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(webkitPolicyPayload({
    message: "Load failed candidate.local.test:8443/terms?_rsc=PRIVATE_RSC_TOKEN then /terms?_rsc=PRIVATE_RELATIVE_TOKEN",
  }), webkitPolicyTitle),
]);
assert.equal(rscQueryFailure.status, "failed");
assert.ok(reporterOutput.includes('page_error_failure_message="Load failed [url] then [url]"'));
assert.doesNotMatch(reporterOutput, /candidate\.local\.test|PRIVATE_RSC_TOKEN|PRIVATE_RELATIVE_TOKEN|_rsc=/u);

const homeDesktopFailure = webkitPolicyPayload({ nearby_requests_truncated: true });
homeDesktopFailure.page_error_details = homeDesktopFailure.page_error_details.map((detail) => ({
  ...detail,
  navigation_checkpoint: "home_desktop_navigation",
}));
homeDesktopFailure.page_error_failure.nearby_requests = homeDesktopFailure.page_error_failure.nearby_requests.map((request) => ({
  ...request,
  checkpoint: "home_desktop_navigation",
  checkpoint_at_error: "home_desktop_navigation",
}));
const homeDesktopReport = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(homeDesktopFailure, webkitPolicyTitle),
]);
assert.equal(homeDesktopReport.status, "failed");
assert.ok(reporterOutput.includes("page_error_failure_name=WebKitNetworkError"));
assert.ok(reporterOutput.includes("page_errors=other:2"));
assert.ok(reporterOutput.includes("page_error_request_temporal_only=truncated=true,"));
assert.doesNotMatch(reporterOutput, /home_reset_navigation/u);

const invalidWebkitFailurePayloads = [
  webkitPolicyPayload({ stack: ["https://private.invalid/_next/static/chunks/x.js?token=PRIVATE_TOKEN:1:2"] }),
  webkitPolicyPayload({ stack: ["/_next/static/../chunks/x.js:1:2"] }),
  webkitPolicyPayload({ stack: Array.from({ length: 5 }, () => "/_next/static/chunks/x.js:1:2") }),
  webkitPolicyPayload({ message: "x".repeat(8193) }),
  webkitPolicyPayload({ nearby_requests: Array.from({ length: 5 }, () => webkitPolicyPayload().page_error_failure.nearby_requests[0]) }),
];
const invalidWebkitFailureReport = policyStateFailureReport(webkitPolicyTitle, "failed", invalidWebkitFailurePayloads.map(
  (payload) => policyStateEvent(payload, webkitPolicyTitle),
));
assert.equal(invalidWebkitFailureReport.status, "failed");
assert.doesNotMatch(reporterOutput, /page_error_failure_name=WebKitNetworkError/u);
const desktopFailureTitle = "candidate:anonymous-public-routes@desktop-chromium";
const desktopFailurePayload = policyStatePayloadFor("candidate:anonymous-public-routes", "desktop-chromium", {
  page_error_count: 1,
  page_errors: [{ error_class: "other", count: 1 }],
  page_error_details: webkitPolicyPayload().page_error_details.map((detail) => ({ ...detail, count: 1 })),
  page_error_failure: webkitPolicyPayload().page_error_failure,
});
const desktopFailureReport = policyStateFailureReport(desktopFailureTitle, "failed", [
  policyStateEvent(desktopFailurePayload, desktopFailureTitle),
]);
assert.equal(desktopFailureReport.status, "failed");
assert.ok(reporterOutput.includes("page_error_failure_name=WebKitNetworkError"));

const unrelatedLaterDetailPayload = webkitPolicyPayload({
  name: "TypeError",
  message: "first unrelated pageerror",
  stack: [],
});
unrelatedLaterDetailPayload.page_error_details = [{
  error_name: "other",
  react_error_code: "none",
  navigation_checkpoint: "home_reset_navigation",
  route_family: "not_applicable",
  source_family: "next_static",
  source_line: 1,
  source_column: 32511,
  source_asset_sha256: "d020c3c73a16644ca9b5c5112d182814795d570fb36e4813358f7b80448e736d",
  count: 2,
}];
const unrelatedLaterDetailReport = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(unrelatedLaterDetailPayload, webkitPolicyTitle),
]);
assert.equal(unrelatedLaterDetailReport.status, "failed");
assert.ok(reporterOutput.includes('page_error_failure_name=TypeError page_error_failure_message="first unrelated pageerror"'));
assert.doesNotMatch(reporterOutput, /page_error_failure_message=.*later detail/u);
const opaqueNameFailureReport = policyStateFailureReport(webkitPolicyTitle, "failed", [
  policyStateEvent(webkitPolicyPayload({ name: "PRIVATE_OPAQUE_NAME_0123456789abcdef0123456789abcdef" }), webkitPolicyTitle),
]);
assert.equal(opaqueNameFailureReport.status, "failed");
assert.ok(reporterOutput.includes("page_error_failure_name=other"));
assert.doesNotMatch(reporterOutput, /PRIVATE_OPAQUE_NAME|0123456789abcdef0123456789abcdef/u);

for (const project of ["desktop-chromium", "pixel-5-chromium", "iphone-13-webkit"]) {
  const artifactTitle = `candidate:artifact-identity@${project}`;
  const artifactPayload = policyStatePayloadFor("candidate:artifact-identity", project, {
    console_errors: [],
    console_error_count: 0,
    page_errors: [],
    page_error_count: 0,
  });
  const artifactPolicyReport = policyStateFailureReport(artifactTitle, "failed", [
    policyStateEvent(artifactPayload, artifactTitle),
    policyStateEvent(artifactPayload, artifactTitle),
  ]);
  assert.equal(artifactPolicyReport.status, "failed");
  assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\]/gu) ?? []).length, 1);
  assert.ok(reporterOutput.includes(`journey=candidate:artifact-identity@${project} project=${project}`));
}

const anonymousPolicyTitle = "candidate:anonymous-public-routes@desktop-chromium";
const anonymousPolicyPayload = policyStatePayload();
const anonymousPolicyOverflow = policyStateFailureReport(anonymousPolicyTitle, "failed", [
  policyStateEvent(anonymousPolicyPayload, anonymousPolicyTitle),
  policyStateEvent(anonymousPolicyPayload, anonymousPolicyTitle),
  policyStateEvent(anonymousPolicyPayload, anonymousPolicyTitle),
]);
assert.equal(anonymousPolicyOverflow.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\]/gu) ?? []).length, 2);
assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\] journey=candidate:anonymous-public-routes@desktop-chromium/gu) ?? []).length, 2);

const userWorkflowPolicyTitle = "candidate:user-workflow@desktop-chromium";
const userWorkflowPolicyPayload = policyStatePayloadFor("candidate:user-workflow", "desktop-chromium", {
  console_errors: [],
  console_error_count: 0,
  page_errors: [],
  page_error_count: 0,
});
const userWorkflowPolicyReport = policyStateFailureReport(userWorkflowPolicyTitle, "failed", Array.from(
  { length: 15 },
  () => policyStateEvent(userWorkflowPolicyPayload, userWorkflowPolicyTitle),
));
assert.equal(userWorkflowPolicyReport.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\]/gu) ?? []).length, 14);
assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\] journey=candidate:user-workflow@desktop-chromium/gu) ?? []).length, 14);

for (const project of ["desktop-chromium", "pixel-5-chromium", "iphone-13-webkit"]) {
  const contentTitle = `candidate:public-content-rendering@${project}`;
  const contentPayload = policyStatePayloadFor("candidate:public-content-rendering", project, {
    console_errors: [],
    console_error_count: 0,
    page_errors: [],
    page_error_count: 0,
  });
  const contentOverflow = policyStateFailureReport(contentTitle, "failed", [
    policyStateEvent(contentPayload, contentTitle),
    policyStateEvent(contentPayload, contentTitle),
  ]);
  assert.equal(contentOverflow.status, "failed");
  assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\]/gu) ?? []).length, 1);
  assert.ok(reporterOutput.includes(`journey=candidate:public-content-rendering@${project} project=${project}`));
}

const userWorkflowMobileTitle = "candidate:user-workflow@pixel-5-chromium";
const userWorkflowMobileReport = captureReport([
  ...allPassed.map((entry) => entry.title === userWorkflowPolicyTitle ? { ...entry, status: "failed" } : entry),
  { title: userWorkflowMobileTitle, status: "failed", expectedStatus: "failed", caseOutcome: "expected" },
], "failed", [
  policyStateEvent(userWorkflowPolicyPayload, userWorkflowPolicyTitle),
  policyStateEvent(policyStatePayloadFor("candidate:user-workflow", "pixel-5-chromium"), userWorkflowMobileTitle),
]);
assert.equal(userWorkflowMobileReport.status, "failed");
assert.deepEqual(userWorkflowMobileReport.test_counts, { total: 11, passed: 9, failed: 2, skipped: 0, flaky: 0 });
assert.match(reporterOutput, /unexpected_test_ids=true/u);
assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\]/gu) ?? []).length, 1);
assert.match(reporterOutput, /\[candidate-policy-state-diagnostic-safe\] journey=candidate:user-workflow@desktop-chromium/u);
assert.doesNotMatch(reporterOutput, /\[candidate-policy-state-diagnostic-safe\] journey=candidate:user-workflow@pixel-5-chromium/u);

const distinctAssetHashes = ["1".repeat(64), "2".repeat(64)];
const distinctAssetPayload = policyStatePayload({
  page_error_count: 2,
  page_errors: [{ error_class: "type_error", count: 2 }],
  page_error_details: distinctAssetHashes.map((source_asset_sha256) => ({
    error_name: "type_error",
    react_error_code: 418,
    navigation_checkpoint: "none",
    route_family: "home",
    source_family: "next_static",
    source_line: 12345,
    source_column: 67,
    source_asset_sha256,
    count: 1,
  })),
});
const distinctAssetReport = policyStateFailureReport(policyStateTitle, "failed", [
  policyStateEvent(distinctAssetPayload),
]);
assert.equal(distinctAssetReport.status, "failed");
assert.match(reporterOutput, new RegExp(`next_static:12345:67:${distinctAssetHashes[0]}:1,`));
assert.match(reporterOutput, new RegExp(`next_static:12345:67:${distinctAssetHashes[1]}:1`));

const standardDomExceptionNames = [
  "abort_error", "constraint_error", "data_clone_error", "data_error", "encoding_error",
  "hierarchy_request_error", "index_size_error", "in_use_attribute_error", "invalid_access_error",
  "invalid_character_error", "invalid_modification_error", "invalid_node_type_error", "invalid_state_error",
  "namespace_error", "network_error", "no_modification_allowed_error", "not_allowed_error", "not_found_error",
  "not_readable_error", "not_supported_error", "operation_error", "quota_exceeded_error", "read_only_error",
  "security_error", "timeout_error", "transaction_inactive_error", "type_mismatch_error", "unknown_error",
  "url_mismatch_error", "version_error", "wrong_document_error",
];
for (const error_name of standardDomExceptionNames) {
  const domExceptionReport = policyStateFailureReport(policyStateTitle, "failed", [policyStateEvent(policyStatePayload({
    page_error_count: 1,
    page_errors: [{ error_class: "error", count: 1 }],
    page_error_details: [{
      error_name,
      react_error_code: "none",
      navigation_checkpoint: "none",
      route_family: "home",
      source_family: "unknown",
      source_line: "unavailable",
      source_column: "unavailable",
      source_asset_sha256: "unavailable",
      count: 1,
    }],
  }))]);
  assert.equal(domExceptionReport.status, "failed");
  assert.ok(reporterOutput.includes(`page_error_details=${error_name}:none:none:home:unknown:unavailable:unavailable:unavailable:1`));
}
const webkitNetworkErrorReport = policyStateFailureReport(policyStateTitle, "failed", [policyStateEvent(policyStatePayload({
  page_error_count: 1,
  page_errors: [{ error_class: "other", count: 1 }],
  page_error_details: [{
    error_name: "webkit_network_error",
    react_error_code: "none",
    navigation_checkpoint: "none",
    route_family: "patch_detail",
    source_family: "next_static",
    source_line: 1,
    source_column: 32511,
    source_asset_sha256: "d020c3c73a16644ca9b5c5112d182814795d570fb36e4813358f7b80448e736d",
    count: 1,
  }],
}))]);
assert.equal(webkitNetworkErrorReport.status, "failed");
assert.ok(reporterOutput.includes(
  "page_error_details=webkit_network_error:none:none:patch_detail:next_static:1:32511:"
  + "d020c3c73a16644ca9b5c5112d182814795d570fb36e4813358f7b80448e736d:1",
));
const policyStateOtherProjectTitle = "candidate:public-content-rendering@iphone-13-webkit";
const policyStateOtherProject = policyStateFailureReport(policyStateOtherProjectTitle, "timedOut", [
  policyStateEvent(policyStatePayload({
    project: "iphone-13-webkit",
    journey: "candidate:public-content-rendering",
    console_errors: [],
    console_error_count: 0,
    page_errors: [],
    page_error_count: 0,
  }), policyStateOtherProjectTitle),
]);
assert.equal(policyStateOtherProject.status, "failed");
assert.match(reporterOutput,
  /journey=candidate:public-content-rendering@iphone-13-webkit project=iphone-13-webkit checkpoint=assert_policy/u);

const policyStatePass = policyStateFailureReport(policyStateTitle, "passed");
assert.equal(policyStatePass.status, "passed");
assert.doesNotMatch(reporterOutput, /candidate-policy-state-diagnostic-safe/u);

const maxConsoleGroups = [
  ["csp", "external_origin"],
  ["resource_http", "content_api"],
  ["next_rsc_fallback", "next_rsc"],
  ["hydration", "next_runtime"],
  ["network", "other_api"],
  ["other", "local_other"],
].map(([category, family]) => ({ category, family, http_status: 599, count: 42 }));
const maxPageGroups = [
  "syntax_error",
  "type_error",
  "reference_error",
  "range_error",
].map((error_class) => ({ error_class, count: 63 }));
const maxPageErrorDetails = [
  ["aggregate_error", 9999, "admin_navigation", "not_applicable", "next_static", 10_000_000, 10_000_000],
  ["unhandled_rejection", "none", "home_mobile_navigation", "not_applicable", "next_static", 10_000_000, 10_000_000],
  ["dom_exception", 9999, "tournament_hard_reload", "not_applicable", "next_static", "unavailable", "unavailable"],
  ["uri_error", "none", "none", "external", "next_static", "unavailable", "unavailable"],
].map(([error_name, react_error_code, navigation_checkpoint, route_family, source_family, source_line, source_column]) => ({
  error_name,
  react_error_code,
  navigation_checkpoint,
  route_family,
  source_family,
  source_line,
  source_column,
  source_asset_sha256: "abcdef0123456789".repeat(4),
  count: 63,
}));
const policyStateMaximum = policyStateFailureReport(policyStateTitle, "failed", [policyStateEvent(policyStatePayload({
  external_origin_count: 255,
  failed_local_count: 255,
  page_error_count: 252,
  console_error_count: 252,
  csp_violation_count: 255,
  console_errors: maxConsoleGroups,
  page_errors: maxPageGroups,
  page_error_details: maxPageErrorDetails,
}))]);
assert.equal(policyStateMaximum.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\]/gu) ?? []).length, 1);
const policyStateMaximumLine = policyStateLine(policyStatePayload({
  external_origin_count: 255,
  failed_local_count: 255,
  page_error_count: 252,
  console_error_count: 252,
  csp_violation_count: 255,
  console_errors: maxConsoleGroups,
  page_errors: maxPageGroups,
  page_error_details: maxPageErrorDetails,
}));
assert.equal(Buffer.byteLength(policyStateMaximumLine, "utf8"), 2287);
const exactLimitPolicyStateReport = policyStateFailureReport(policyStateTitle, "failed", [
  {
    title: policyStateTitle,
    chunk: policyStateLineAtBytes(JSON.parse(policyStateMaximumLine.slice(policyStateDiagnosticPrefix.length)), 3072),
  },
]);
assert.equal(exactLimitPolicyStateReport.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\]/gu) ?? []).length, 1);

const policyStateDetailTruncation = policyStateFailureReport(policyStateTitle, "failed", [policyStateEvent(policyStatePayload({
  page_error_count: 3,
  page_errors: [
    { error_class: "type_error", count: 2 },
    { error_class: "reference_error", count: 1 },
  ],
  page_error_details: [
    {
      error_name: "type_error",
      react_error_code: 418,
      navigation_checkpoint: "tournament_detail_navigation",
      route_family: "not_applicable",
      source_family: "next_runtime",
      source_line: 24,
      source_column: 9,
      source_asset_sha256: "unavailable",
      count: 2,
    },
  ],
  page_truncated: true,
}))]);
assert.equal(policyStateDetailTruncation.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\]/gu) ?? []).length, 1);
assert.match(reporterOutput,
  /page_error_count=3 .* page_truncated=true page_errors=type_error:2,reference_error:1 page_error_details=type_error:418:tournament_detail_navigation:not_applicable:next_runtime:24:9:unavailable:2/u);
assert.doesNotMatch(reporterOutput, /PRIVATE_POLICY_MARKER|private_family|private-project/u);

const invalidPolicyState = (mutate) => {
  const payload = structuredClone(policyStatePayload());
  mutate(payload);
  return payload;
};
const invalidPolicyStateEvents = [
  policyStateEvent(invalidPolicyState((payload) => { payload.private_error = "PRIVATE_POLICY_MARKER"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.project = "private-project"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.journey = "candidate:user-workflow"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.checkpoint = "private-checkpoint"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.external_origin_count = 256; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.console_error_count = "3"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.console_truncated = "false"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.console_errors[0].category = "PRIVATE_POLICY_MARKER"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.console_errors[0].family = "private_family"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.console_errors[0].http_status = "503"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.console_errors[0].count = 0; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.console_errors.push(...Array(5).fill(payload.console_errors[0])); })),
  policyStateEvent(invalidPolicyState((payload) => { payload.console_errors.push({ ...payload.console_errors[0] }); })),
  policyStateEvent(invalidPolicyState((payload) => { payload.console_error_count = 2; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.console_truncated = true; payload.console_error_count = 2; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_errors[0].error_class = "PRIVATE_POLICY_MARKER"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_errors[0].count = 0; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].error_name = "PRIVATE_POLICY_MARKER"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].react_error_code = 10000; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].navigation_checkpoint = "private-checkpoint"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].route_family = "not_applicable"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].source_family = "private-source"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].source_line = 0; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].source_column = 10_000_001; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].source_asset_sha256 = "A".repeat(64); })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].source_asset_sha256 = "a".repeat(63); })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].source_asset_sha256 = 42; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].source_family = "unknown"; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].count = 0; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].private_stack = "PRIVATE_POLICY_MARKER"; })),
  policyStateEvent(invalidPolicyState((payload) => {
    payload.page_error_details.push(...Array(3).fill(payload.page_error_details[0]));
    payload.page_error_count = 5;
    payload.page_errors = [{ error_class: "type_error", count: 5 }];
  })),
  policyStateEvent(invalidPolicyState((payload) => {
    payload.page_error_details = [payload.page_error_details[0], { ...payload.page_error_details[0] }];
  })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details[0].navigation_checkpoint = "home_mobile_navigation"; })),
  policyStateEvent(invalidPolicyState((payload) => {
    payload.page_error_details[0].navigation_checkpoint = "home_mobile_navigation";
    payload.page_error_details[0].route_family = "unknown";
  })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_truncated = true; payload.page_error_count = 1; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_details = []; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_error_count = 1; })),
  policyStateEvent(invalidPolicyState((payload) => { payload.page_truncated = true; payload.page_error_count = 1; })),
  {
    title: policyStateTitle,
    chunk: policyStateLineAtBytes(policyStatePayload(), 24577),
  },
  { title: policyStateTitle, chunk: `${policyStateLine().trimEnd()}\r\n` },
];
const policyStateSanitizerControl = policyStateFailureReport(policyStateTitle, "failed", [
  policyStateEvent(policyStatePayload(), policyStateTitle),
]);
assert.equal(policyStateSanitizerControl.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\]/gu) ?? []).length, 1);
for (const invalidEvent of invalidPolicyStateEvents) {
  const rejectedPolicyState = policyStateFailureReport(policyStateTitle, "failed", [invalidEvent]);
  assert.equal(rejectedPolicyState.status, "failed");
  assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-safe\]/gu) ?? []).length, 0);
  assert.equal((reporterOutput.match(/\[candidate-policy-state-diagnostic-rejected-safe\]/gu) ?? []).length, 1);
  assert.doesNotMatch(reporterOutput, /candidate-policy-state-diagnostic\] |PRIVATE_POLICY_MARKER|private_family|private-project/u);
  assert.doesNotMatch(JSON.stringify(rejectedPolicyState), /candidate-policy-state-diagnostic|PRIVATE_POLICY_MARKER|private_family/u);
}

const policyStatePrivateTitle = "private-extra-title@private-project";
const rejectedPolicyStateTitle = captureReport([
  ...allPassed,
  { title: policyStatePrivateTitle, status: "failed", expectedStatus: "failed", caseOutcome: "expected" },
], "failed", [policyStateEvent(policyStatePayload(), policyStatePrivateTitle)]);
assert.equal(rejectedPolicyStateTitle.status, "failed");
assert.equal(rejectedPolicyStateTitle.test_counts.failed, 1);
assert.match(reporterOutput, /unexpected_test_ids=true/u);
assert.doesNotMatch(reporterOutput, /candidate-policy-state-diagnostic-safe|PRIVATE_POLICY_MARKER|private-extra-title|private-project/u);

const workflowCheckpointPrefix = "[candidate-workflow-checkpoint-diagnostic] ";
const workflowCheckpointTitle = "candidate:user-workflow@desktop-chromium";
const workflowCheckpointPayload = (overrides = {}) => ({
  project: "desktop-chromium",
  journey: "candidate:user-workflow",
  checkpoint: "tournament_create",
  api_operation: "tournament_create",
  api_stage: "status",
  expected_status: 201,
  actual_status: 409,
  error_class: "error",
  ...overrides,
});
const workflowCheckpointLine = (payload = workflowCheckpointPayload()) => (
  `${workflowCheckpointPrefix}${JSON.stringify(payload)}\n`
);
const workflowCheckpointEvent = (payload, title = workflowCheckpointTitle) => ({ title, chunk: workflowCheckpointLine(payload) });
const workflowCheckpointReport = (status, events = [workflowCheckpointEvent(workflowCheckpointPayload())]) => captureReport(
  allPassed.map((entry) => entry.title === workflowCheckpointTitle ? { ...entry, status } : entry),
  "passed",
  events,
);
const workflowCheckpointFailure = workflowCheckpointReport("failed", [
  { title: workflowCheckpointTitle, chunk: Buffer.from(workflowCheckpointLine().slice(0, 79)) },
  { title: workflowCheckpointTitle, chunk: Buffer.from(workflowCheckpointLine().slice(79)) },
  workflowCheckpointEvent(workflowCheckpointPayload()),
]);
assert.equal(workflowCheckpointFailure.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-workflow-checkpoint-safe\]/gu) ?? []).length, 1);
assert.ok(reporterOutput.includes(
  "[candidate-workflow-checkpoint-safe] journey=candidate:user-workflow@desktop-chromium"
  + " project=desktop-chromium checkpoint=tournament_create api_operation=tournament_create"
  + " api_stage=status expected_status=201 actual_status=409 error_class=error\n",
));
assert.doesNotMatch(reporterOutput, /candidate-workflow-checkpoint-diagnostic\] /u);

const workflowUiFailure = workflowCheckpointReport("interrupted", [workflowCheckpointEvent(workflowCheckpointPayload({
  checkpoint: "profile_edit",
  api_operation: "none",
  api_stage: "none",
  expected_status: "unavailable",
  actual_status: "unavailable",
  error_class: "type_error",
}))]);
assert.equal(workflowUiFailure.status, "failed");
assert.match(reporterOutput,
  /checkpoint=profile_edit api_operation=none api_stage=none expected_status=unavailable actual_status=unavailable error_class=type_error/u);

const workflowAfterRequestFailure = workflowCheckpointReport("timedOut", [workflowCheckpointEvent(workflowCheckpointPayload({
  checkpoint: "registration",
  api_operation: "registration_open",
  api_stage: "request",
  expected_status: 200,
  actual_status: "unavailable",
  error_class: "timeout",
}))]);
assert.equal(workflowAfterRequestFailure.status, "failed");
assert.match(reporterOutput, /checkpoint=registration api_operation=registration_open api_stage=request expected_status=200 actual_status=unavailable error_class=timeout/u);

const workflowLaterUiFailure = workflowCheckpointReport("failed", [workflowCheckpointEvent(workflowCheckpointPayload({
  checkpoint: "bracket_player_reload",
  api_operation: "none",
  api_stage: "none",
  expected_status: "unavailable",
  actual_status: "unavailable",
  error_class: "assertion",
}))]);
assert.equal(workflowLaterUiFailure.status, "failed");
assert.match(reporterOutput,
  /checkpoint=bracket_player_reload api_operation=none api_stage=none expected_status=unavailable actual_status=unavailable error_class=assertion/u);

const workflowOrganizerReloadFailure = workflowCheckpointReport("failed", [workflowCheckpointEvent(workflowCheckpointPayload({
  checkpoint: "bracket_organizer_reload",
  api_operation: "none",
  api_stage: "none",
  expected_status: "unavailable",
  actual_status: "unavailable",
  error_class: "assertion",
}))]);
assert.equal(workflowOrganizerReloadFailure.status, "failed");
assert.match(reporterOutput,
  /checkpoint=bracket_organizer_reload api_operation=none api_stage=none expected_status=unavailable actual_status=unavailable error_class=assertion/u);

const workflowPlayerClockInstallFailure = workflowCheckpointReport("failed", [workflowCheckpointEvent(workflowCheckpointPayload({
  checkpoint: "player_clock_install",
  api_operation: "none",
  api_stage: "none",
  expected_status: "unavailable",
  actual_status: "unavailable",
  error_class: "error",
}))]);
assert.equal(workflowPlayerClockInstallFailure.status, "failed");
assert.match(reporterOutput, /checkpoint=player_clock_install api_operation=none api_stage=none/u);

for (const checkpoint of ["bracket_score_focus", "bracket_score_ready", "match_report_click", "match_report", "match_report_response"]) {
  const reporting = checkpoint === "match_report" || checkpoint === "match_report_response";
  const scoreFailure = workflowCheckpointReport("failed", [workflowCheckpointEvent(workflowCheckpointPayload({
    checkpoint,
    api_operation: reporting ? "match_report" : "none",
    api_stage: reporting ? "request" : "none",
    expected_status: reporting ? 200 : "unavailable",
    actual_status: "unavailable",
    error_class: "timeout",
  }))]);
  assert.equal(scoreFailure.status, "failed");
  assert.ok(reporterOutput.includes(`checkpoint=${checkpoint} api_operation=${reporting ? "match_report" : "none"} `));
}

const workflowMatchReportJsonFailure = workflowCheckpointReport("failed", [workflowCheckpointEvent(workflowCheckpointPayload({
  checkpoint: "match_report",
  api_operation: "match_report",
  api_stage: "json",
  expected_status: 200,
  actual_status: 200,
  error_class: "other",
}))]);
assert.equal(workflowMatchReportJsonFailure.status, "failed");
assert.match(reporterOutput,
  /checkpoint=match_report api_operation=match_report api_stage=json expected_status=200 actual_status=200 error_class=other/u);

const workflowPass = workflowCheckpointReport("passed");
assert.equal(workflowPass.status, "passed");
assert.doesNotMatch(reporterOutput, /candidate-workflow-checkpoint-safe/u);

const inviteCheckpoint = workflowCheckpointPayload({
  checkpoint: "registration_ui",
  api_operation: "none",
  api_stage: "none",
  expected_status: "unavailable",
  actual_status: "unavailable",
  invite_flight: "request_failed_after_headers",
});
for (const outcome of [
  "headers_timeout", "request_failed_before_headers", "request_failed_after_headers", "http_non_200",
  "finish_non_null", "finish_rejected", "finish_timeout", "cancelled",
]) {
  workflowCheckpointReport("failed", [workflowCheckpointEvent({ ...inviteCheckpoint, invite_flight: outcome })]);
  assert.ok(reporterOutput.includes(` invite_flight=${outcome}\n`));
}
workflowCheckpointReport("passed", [workflowCheckpointEvent(inviteCheckpoint)]);
assert.doesNotMatch(reporterOutput, /invite_flight/u);
for (const invalid of [
  { ...inviteCheckpoint, checkpoint: "profile_edit" },
  { ...inviteCheckpoint, invite_flight: "completed" },
  { ...inviteCheckpoint, invite_flight: "https://private.invalid/?invite_code=PRIVATE_WORKFLOW_MARKER" },
  { ...inviteCheckpoint, message: "PRIVATE_WORKFLOW_MARKER" },
  workflowCheckpointPayload({ checkpoint: "registration_ui", invite_flight: "finish_timeout" }),
]) {
  const report = workflowCheckpointReport("failed", [workflowCheckpointEvent(invalid)]);
  assert.doesNotMatch(reporterOutput, /candidate-workflow-checkpoint|invite_flight|PRIVATE_WORKFLOW_MARKER/u);
  assert.doesNotMatch(JSON.stringify(report), /PRIVATE_WORKFLOW_MARKER|private\.invalid/u);
}

const invalidWorkflowCheckpoint = (mutate) => {
  const payload = structuredClone(workflowCheckpointPayload());
  mutate(payload);
  return payload;
};
const invalidWorkflowEvents = [
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.private_message = "PRIVATE_WORKFLOW_MARKER"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.project = "pixel-5-chromium"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.journey = "candidate:public-content-rendering"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.checkpoint = "PRIVATE_WORKFLOW_MARKER"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.checkpoint = "bracket_view"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.checkpoint = "bracket_player_clock_install"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.api_operation = "private_operation"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.api_stage = "private_stage"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.expected_status = 99; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.actual_status = 600; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.error_class = "PRIVATE_WORKFLOW_MARKER"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.api_operation = "none"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.api_stage = "none"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.expected_status = "unavailable"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.actual_status = "unavailable"; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.api_stage = "request"; payload.actual_status = 409; })),
  workflowCheckpointEvent(invalidWorkflowCheckpoint((payload) => { payload.api_stage = "json"; payload.actual_status = "unavailable"; })),
  {
    title: workflowCheckpointTitle,
    chunk: `${workflowCheckpointLine().trimEnd()}${" ".repeat(800)}\n`,
  },
  { title: workflowCheckpointTitle, chunk: `${workflowCheckpointLine().trimEnd()}\r\n` },
];
const workflowCheckpointSanitizerControl = workflowCheckpointReport("failed", [
  workflowCheckpointEvent(workflowCheckpointPayload(), workflowCheckpointTitle),
]);
assert.equal(workflowCheckpointSanitizerControl.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-workflow-checkpoint-safe\]/gu) ?? []).length, 1);
for (const invalidEvent of invalidWorkflowEvents) {
  const rejectedWorkflowCheckpoint = workflowCheckpointReport("failed", [invalidEvent]);
  assert.equal(rejectedWorkflowCheckpoint.status, "failed");
  assert.equal((reporterOutput.match(/\[candidate-workflow-checkpoint-safe\]/gu) ?? []).length, 0);
  assert.doesNotMatch(reporterOutput, /candidate-workflow-checkpoint-diagnostic\] |PRIVATE_WORKFLOW_MARKER|private_operation|private_stage/u);
  assert.doesNotMatch(JSON.stringify(rejectedWorkflowCheckpoint), /candidate-workflow-checkpoint-diagnostic|PRIVATE_WORKFLOW_MARKER|private_operation/u);
}

const workflowPrivateTitle = "private-extra-title@private-project";
const rejectedWorkflowTitle = captureReport([
  ...allPassed,
  { title: workflowPrivateTitle, status: "failed", expectedStatus: "failed", caseOutcome: "expected" },
], "failed", [workflowCheckpointEvent(workflowCheckpointPayload(), workflowPrivateTitle)]);
assert.equal(rejectedWorkflowTitle.status, "failed");
assert.equal(rejectedWorkflowTitle.test_counts.failed, 1);
assert.match(reporterOutput, /unexpected_test_ids=true/u);
assert.doesNotMatch(reporterOutput, /candidate-workflow-checkpoint-safe|PRIVATE_WORKFLOW_MARKER|private-extra-title|private-project/u);

const adminDenialDiagnosticPrefix = "[candidate-admin-denial-diagnostic] ";
const adminDenialTitle = "candidate:anonymous-public-routes@desktop-chromium";
const adminDenialPayload = (overrides = {}) => ({
  project: "desktop-chromium",
  journey: "candidate:anonymous-public-routes",
  checkpoint: "admin_denial_probe",
  api_status: 200,
  browser_status: 404,
  browser_route_key: "admin_page",
  browser_resource_type: "document",
  browser_is_main_frame_get: true,
  browser_no_redirect: true,
  non_2xx_count: 1,
  non_2xx_truncated: false,
  non_2xx_responses: [
    { route_key: "admin_page", status: 404, resource_type: "document", is_navigation: true, same_origin_bundle_target: false, count: 1 },
  ],
  admin_404_count: 1,
  console_404_count: 1,
  console_other_count: 0,
  console_truncated: false,
  failed_local_count: 0,
  external_origin_count: 0,
  page_error_count: 0,
  csp_violation_count: 0,
  ...overrides,
});
const adminDenialLine = (payload = adminDenialPayload()) => (
  `${adminDenialDiagnosticPrefix}${JSON.stringify(payload)}\n`
);
const adminDenialEvent = (payload, title = adminDenialTitle) => ({ title, chunk: adminDenialLine(payload) });
const adminDenialFailureReport = (status, events = [adminDenialEvent(adminDenialPayload())], title = adminDenialTitle) => captureReport(
  allPassed.map((entry) => entry.title === title ? { ...entry, status } : entry),
  "passed",
  events,
);

const adminDenialFailure = adminDenialFailureReport("failed", [
  { title: adminDenialTitle, chunk: Buffer.from(adminDenialLine().slice(0, 113)) },
  { title: adminDenialTitle, chunk: Buffer.from(adminDenialLine().slice(113)) },
  adminDenialEvent(adminDenialPayload()),
]);
assert.equal(adminDenialFailure.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-admin-denial-diagnostic-safe\]/gu) ?? []).length, 1);
assert.match(reporterOutput,
  /journey=candidate:anonymous-public-routes@desktop-chromium project=desktop-chromium checkpoint=admin_denial_probe api_status=200 browser_status=404 browser_route_key=admin_page browser_resource_type=document browser_is_main_frame_get=true browser_no_redirect=true non_2xx_count=1 non_2xx_truncated=false non_2xx_responses=admin_page:404:document:navigation:false:1 admin_404_count=1 console_404_count=1 console_other_count=0 console_truncated=false failed_local_count=0 external_origin_count=0 page_error_count=0 csp_violation_count=0/u);
assert.doesNotMatch(reporterOutput, /candidate-admin-denial-diagnostic\] /u);

const adminDenialBundledImageRedirects = adminDenialFailureReport("failed", [adminDenialEvent(adminDenialPayload({
  non_2xx_count: 3,
  non_2xx_responses: [
    { route_key: "admin_page", status: 404, resource_type: "document", is_navigation: true, same_origin_bundle_target: false, count: 1 },
    { route_key: "hero_image_api", status: 307, resource_type: "image", is_navigation: false, same_origin_bundle_target: true, count: 1 },
    { route_key: "rank_image_api", status: 307, resource_type: "image", is_navigation: false, same_origin_bundle_target: true, count: 1 },
  ],
}))]);
assert.equal(adminDenialBundledImageRedirects.status, "failed");
assert.match(reporterOutput,
  /non_2xx_count=3 non_2xx_truncated=false non_2xx_responses=admin_page:404:document:navigation:false:1,hero_image_api:307:image:subresource:true:1,rank_image_api:307:image:subresource:true:1/u);

const adminDenialUnknownApiRedirect = adminDenialFailureReport("failed", [adminDenialEvent(adminDenialPayload({
  non_2xx_count: 2,
  non_2xx_responses: [
    { route_key: "admin_page", status: 404, resource_type: "document", is_navigation: true, same_origin_bundle_target: false, count: 1 },
    { route_key: "api", status: 307, resource_type: "image", is_navigation: false, same_origin_bundle_target: false, count: 1 },
  ],
}))]);
assert.equal(adminDenialUnknownApiRedirect.status, "failed");
assert.match(reporterOutput, /api:307:image:subresource:false:1/u);

const adminApiFailure = adminDenialFailureReport("failed", [adminDenialEvent(adminDenialPayload({
  api_status: 503,
  browser_status: "unavailable",
  browser_route_key: "unavailable",
  browser_resource_type: "unavailable",
  browser_is_main_frame_get: false,
  browser_no_redirect: false,
  non_2xx_count: 0,
  non_2xx_truncated: false,
  non_2xx_responses: [],
  admin_404_count: 0,
  console_404_count: 0,
  console_other_count: 0,
  console_truncated: false,
  failed_local_count: 0,
  external_origin_count: 0,
  page_error_count: 0,
  csp_violation_count: 0,
}))]);
assert.equal(adminApiFailure.status, "failed");
assert.match(reporterOutput,
  /checkpoint=admin_denial_probe api_status=503 browser_status=unavailable browser_route_key=unavailable browser_resource_type=unavailable browser_is_main_frame_get=false browser_no_redirect=false non_2xx_count=0 non_2xx_truncated=false non_2xx_responses=none/u);

const adminDenialRejectedProof = adminDenialFailureReport("failed", [adminDenialEvent(adminDenialPayload({
  api_status: 503,
  browser_status: 500,
  browser_route_key: "invalid",
  browser_resource_type: "unavailable",
  browser_is_main_frame_get: false,
  browser_no_redirect: false,
  non_2xx_count: 255,
  non_2xx_truncated: true,
  non_2xx_responses: [
    { route_key: "external", status: 500, resource_type: "fetch", is_navigation: false, same_origin_bundle_target: false, count: 1 },
  ],
  admin_404_count: 0,
  console_404_count: 3,
  console_other_count: 4,
  console_truncated: true,
  failed_local_count: 5,
  external_origin_count: 6,
  page_error_count: 7,
  csp_violation_count: 8,
}))]);
assert.equal(adminDenialRejectedProof.status, "failed");
assert.match(reporterOutput,
  /browser_status=500 browser_route_key=invalid browser_resource_type=unavailable browser_is_main_frame_get=false browser_no_redirect=false non_2xx_count=255 non_2xx_truncated=true/u);
assert.match(reporterOutput, /console_404_count=3 console_other_count=4 console_truncated=true failed_local_count=5 external_origin_count=6 page_error_count=7 csp_violation_count=8/u);

const adminDenialSaturatedCounters = adminDenialFailureReport("failed", [adminDenialEvent(adminDenialPayload({
  non_2xx_count: 255,
  non_2xx_truncated: true,
  non_2xx_responses: [
    { route_key: "admin_page", status: 404, resource_type: "document", is_navigation: true, same_origin_bundle_target: false, count: 255 },
    { route_key: "external", status: 503, resource_type: "fetch", is_navigation: false, same_origin_bundle_target: false, count: 255 },
  ],
  admin_404_count: 255,
  console_404_count: 255,
  csp_violation_count: "unavailable",
}))]);
assert.equal(adminDenialSaturatedCounters.status, "failed");
assert.match(reporterOutput,
  /non_2xx_count=255 non_2xx_truncated=true non_2xx_responses=admin_page:404:document:navigation:false:255,external:503:fetch:subresource:false:255 admin_404_count=255 console_404_count=255/u);
assert.match(reporterOutput, /csp_violation_count=unavailable/u);

const adminDenialPass = adminDenialFailureReport("passed");
assert.equal(adminDenialPass.status, "passed");
assert.doesNotMatch(reporterOutput, /candidate-admin-denial-diagnostic-safe/u);

for (const project of publicProjects) {
  const title = `candidate:anonymous-public-routes@${project}`;
  const report = adminDenialFailureReport("failed", [adminDenialEvent(adminDenialPayload({ project }), title)], title);
  assert.equal(report.status, "failed");
  assert.match(reporterOutput, new RegExp(`journey=candidate:anonymous-public-routes@${project} project=${project}`, "u"));
}

const invalidAdminDenial = (mutate) => {
  const payload = structuredClone(adminDenialPayload());
  mutate(payload);
  return payload;
};
const invalidAdminDenialEvents = [
  adminDenialEvent(invalidAdminDenial((payload) => { payload.private_url = "https://private.invalid/path"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.project = "private-project"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.journey = "candidate:user-workflow"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.checkpoint = "private-checkpoint"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.api_status = 99; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.browser_status = "404"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.browser_route_key = "private-route"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.browser_resource_type = "private-type"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.browser_is_main_frame_get = "true"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.browser_no_redirect = 1; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_count = 256; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_truncated = "false"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_responses[0].route_key = "private-route"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_responses[0].route_key = "unavailable"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_responses[0].status = "404"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_responses[0].status = "unavailable"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_responses[0].resource_type = "private-type"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_responses[0].is_navigation = "true"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_responses[0].same_origin_bundle_target = "true"; })),
  adminDenialEvent(invalidAdminDenial((payload) => {
    payload.non_2xx_responses[0].route_key = "api";
    payload.non_2xx_responses[0].status = 307;
    payload.non_2xx_responses[0].resource_type = "image";
    payload.non_2xx_responses[0].is_navigation = false;
    payload.non_2xx_responses[0].same_origin_bundle_target = true;
  })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_responses[0].count = 0; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_responses.push(...Array(8).fill(payload.non_2xx_responses[0])); })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.non_2xx_count = 2; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.admin_404_count = 0; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.console_404_count = 256; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.console_truncated = "false"; })),
  adminDenialEvent(invalidAdminDenial((payload) => { payload.csp_violation_count = "0"; })),
  adminDenialEvent(adminDenialPayload(), "private-extra-title@private-project"),
  {
    title: adminDenialTitle,
    chunk: `${adminDenialLine().trimEnd()}${" ".repeat(1600)}\n`,
  },
  { title: adminDenialTitle, chunk: `${adminDenialLine().trimEnd()}\r\n` },
];
for (const invalidEvent of invalidAdminDenialEvents) {
  const rejectedAdminDenial = adminDenialFailureReport("failed", [invalidEvent]);
  assert.equal(rejectedAdminDenial.status, "failed");
  assert.equal((reporterOutput.match(/\[candidate-admin-denial-diagnostic-safe\]/gu) ?? []).length, 0);
  assert.doesNotMatch(reporterOutput, /candidate-admin-denial-diagnostic\] |private\.invalid|private-project|private-route|private-type/u);
  assert.doesNotMatch(JSON.stringify(rejectedAdminDenial), /candidate-admin-denial-diagnostic|private\.invalid|private-project/u);
}

const requestDiagnosticPrefix = "[candidate-request-failure-diagnostic] ";
const requestDiagnosticTitle = "candidate:public-content-rendering@desktop-chromium";
const requestFailureEntry = (overrides = {}) => ({
  family: "content_api",
  resource_type: "xhr",
  is_navigation: false,
  failure: "connection",
  count: 1,
  ownership: "outside_action",
  method: "GET",
  departure_checkpoint: "none",
  departure_action: "not_applicable",
  departure_result: "not_applicable",
  page_relation: "unavailable",
  frame_relation: "unavailable",
  target_relation: "not_applicable",
  ...overrides,
});
const requestDiagnosticPayload = (overrides = {}) => ({
  project: "desktop-chromium",
  journey: "candidate:public-content-rendering",
  checkpoint: "policy_requests",
  failure_count: 3,
  failures: [
    requestFailureEntry({ count: 2 }),
    requestFailureEntry({ family: "document", resource_type: "document", is_navigation: true, failure: "blocked_response_policy", ownership: "navigation", method: "GET" }),
  ],
  truncated: false,
  ...overrides,
});
const requestDiagnosticLine = (payload) => `${requestDiagnosticPrefix}${JSON.stringify(payload)}\n`;
const requestDiagnosticEvent = (title, payload) => ({ title, chunk: requestDiagnosticLine(payload) });
const requestDiagnosticFailureReport = (events) => captureReport(
  allPassed.map((entry) => entry.title === requestDiagnosticTitle ? { ...entry, status: "failed" } : entry),
  "passed",
  events,
);
const requestDiagnosticLineAtBytes = (payload, byteLength) => {
  const line = requestDiagnosticLine(payload);
  const padding = byteLength - Buffer.byteLength(line, "utf8");
  assert.ok(padding >= 0);
  return `${line.slice(0, -1)}${" ".repeat(padding)}\n`;
};
const requestSafeLine = "[candidate-request-failure-safe] journey=candidate:public-content-rendering@desktop-chromium"
  + " checkpoint=policy_requests failure_count=3 truncated=false"
  + " failures=content_api:xhr:subresource:connection:2:outside_action:GET:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable"
  + ",document:document:navigation:blocked_response_policy:1:navigation:GET:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable\n";
const validRequestLine = requestDiagnosticLine(requestDiagnosticPayload());
const requestSplitBytes = Buffer.from(validRequestLine, "utf8");
const requestSplitAt = Math.floor(requestSplitBytes.length / 2);
const requestSplitReport = requestDiagnosticFailureReport([
  { title: requestDiagnosticTitle, chunk: requestSplitBytes.subarray(0, requestSplitAt) },
  { title: requestDiagnosticTitle, chunk: requestSplitBytes.subarray(requestSplitAt) },
]);
assert.equal(requestSplitReport.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-request-failure-safe\]/gu) ?? []).length, 1);
assert.ok(reporterOutput.includes(requestSafeLine));
assert.doesNotMatch(reporterOutput, /\[candidate-request-failure-diagnostic\] /u);
assert.doesNotMatch(JSON.stringify(requestSplitReport), /\[candidate-request-failure-diagnostic\]/u);
const requestDiagnosticPassReport = captureReport(allPassed, "passed", [
  requestDiagnosticEvent(requestDiagnosticTitle, requestDiagnosticPayload()),
]);
assert.equal(requestDiagnosticPassReport.status, "passed");
assert.equal((reporterOutput.match(/\[candidate-request-failure-safe\]/gu) ?? []).length, 0);

const minimumRequestPayload = requestDiagnosticPayload({
  failure_count: 1,
  failures: [requestFailureEntry({ family: "local_other", resource_type: "other", failure: "other" })],
});
const minimumRequestReport = requestDiagnosticFailureReport([
  requestDiagnosticEvent(requestDiagnosticTitle, minimumRequestPayload),
]);
assert.equal(minimumRequestReport.status, "failed");
assert.ok(reporterOutput.includes("failure_count=1 truncated=false failures=local_other:other:subresource:other:1:outside_action:GET:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable\n"));

const externalOriginRequestReport = requestDiagnosticFailureReport([
  requestDiagnosticEvent(requestDiagnosticTitle, requestDiagnosticPayload({
    failure_count: 1,
    failures: [requestFailureEntry({ family: "external_origin", resource_type: "image", failure: "blocked_client", ownership: "untracked" })],
  })),
]);
assert.equal(externalOriginRequestReport.status, "failed");
assert.ok(reporterOutput.includes(
  "checkpoint=policy_requests failure_count=1 truncated=false failures=external_origin:image:subresource:blocked_client:1:untracked:GET:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable\n",
));

const nextRscRequestReport = requestDiagnosticFailureReport([
  requestDiagnosticEvent(requestDiagnosticTitle, requestDiagnosticPayload({
    failure_count: 1,
    failures: [requestFailureEntry({ family: "next_rsc", resource_type: "fetch", failure: "aborted" })],
  })),
]);
assert.equal(nextRscRequestReport.status, "failed");
assert.ok(reporterOutput.includes(
  "checkpoint=policy_requests failure_count=1 truncated=false failures=next_rsc:fetch:subresource:aborted:1:outside_action:GET:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable\n",
));

const requestCorrelationPayload = requestDiagnosticPayload({
  failure_count: 8,
  failures: [
    requestFailureEntry({
      departure_checkpoint: "tournament_hard_reload",
      departure_action: "navigation",
      departure_result: "completed",
      page_relation: "same_page",
      frame_relation: "main_frame",
      target_relation: "target_family_match",
    }),
    requestFailureEntry({
      departure_checkpoint: "tournament_link_click",
      departure_action: "navigation",
      departure_result: "completed",
      page_relation: "same_page",
      frame_relation: "main_frame",
      target_relation: "unknown",
    }),
    requestFailureEntry({ ownership: "untracked", method: "POST" }),
    requestFailureEntry({ ownership: "outside_action", method: "PUT" }),
    requestFailureEntry({
      departure_checkpoint: "home_desktop_navigation",
      departure_action: "navigation",
      departure_result: "completed",
      page_relation: "other_page",
      frame_relation: "main_frame",
      target_relation: "target_family_match",
      method: "PATCH",
    }),
    requestFailureEntry({
      departure_checkpoint: "bracket_navigation",
      departure_action: "navigation",
      departure_result: "completed",
      page_relation: "same_page",
      frame_relation: "subframe",
      target_relation: "source_family_match",
      method: "DELETE",
    }),
    requestFailureEntry({
      departure_checkpoint: "tournament_hard_reload",
      departure_action: "navigation",
      departure_result: "active",
      page_relation: "same_page",
      frame_relation: "main_frame",
      target_relation: "target_family_match",
      method: "HEAD",
    }),
    requestFailureEntry({
      departure_checkpoint: "tournament_link_click",
      departure_action: "page_close",
      departure_result: "failed",
      page_relation: "unavailable",
      frame_relation: "unavailable",
      target_relation: "source_family_match",
      method: "OPTIONS",
    }),
  ],
});
const correlationReport = requestDiagnosticFailureReport([
  requestDiagnosticEvent(requestDiagnosticTitle, requestCorrelationPayload),
]);
assert.equal(correlationReport.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-request-failure-safe\]/gu) ?? []).length, 1);
assert.match(reporterOutput, /GET:tournament_hard_reload:navigation:completed:same_page:main_frame:target_family_match/u);
assert.match(reporterOutput, /completed:same_page:main_frame:unknown/u);
assert.match(reporterOutput, /outside_action:PUT:none:not_applicable:not_applicable/u);
assert.match(reporterOutput, /other_page:main_frame:target_family_match/u);
assert.match(reporterOutput, /same_page:subframe:source_family_match/u);
assert.match(reporterOutput, /active:same_page:main_frame:target_family_match/u);
assert.match(reporterOutput, /failed:unavailable:unavailable:source_family_match/u);

const requestUnavailableMetadataReport = requestDiagnosticFailureReport([
  requestDiagnosticEvent(requestDiagnosticTitle, requestDiagnosticPayload({
    failure_count: 2,
    failures: [
      requestFailureEntry({
        departure_checkpoint: "unavailable",
        departure_action: "navigation",
        departure_result: "completed",
        page_relation: "same_page",
        frame_relation: "main_frame",
        target_relation: "target_family_match",
      }),
      requestFailureEntry({
        departure_checkpoint: "unavailable",
        departure_action: "unavailable",
        departure_result: "unavailable",
        page_relation: "unavailable",
        frame_relation: "unavailable",
        target_relation: "other_family",
        method: "POST",
      }),
    ],
  })),
]);
assert.equal(requestUnavailableMetadataReport.status, "failed");
assert.match(reporterOutput, /unavailable:navigation:completed:same_page:main_frame:target_family_match/u);
assert.match(reporterOutput, /unavailable:unavailable:unavailable:unavailable:unavailable:other_family/u);

const requestExactLimitLine = requestDiagnosticLineAtBytes(requestDiagnosticPayload(), 3584);
assert.equal(Buffer.byteLength(requestExactLimitLine, "utf8"), 3584);
const exactLimitRequestReport = requestDiagnosticFailureReport([
  { title: requestDiagnosticTitle, chunk: requestExactLimitLine },
]);
assert.equal(exactLimitRequestReport.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-request-failure-safe\]/gu) ?? []).length, 1);
assert.ok(reporterOutput.includes(requestSafeLine));

const requestMaximumCountPayload = requestDiagnosticPayload({
  failure_count: 255,
  failures: [requestFailureEntry({ family: "other_api", resource_type: "other", failure: "unknown", count: 255 })],
});
const maximumRequestReport = requestDiagnosticFailureReport([
  requestDiagnosticEvent(requestDiagnosticTitle, requestMaximumCountPayload),
]);
assert.equal(maximumRequestReport.status, "failed");
assert.ok(reporterOutput.includes(
  "checkpoint=policy_requests failure_count=255 truncated=false failures=other_api:other:subresource:unknown:255:outside_action:GET:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable\n",
));

const truncatedRequestPayload = requestDiagnosticPayload({
  failure_count: 4,
  truncated: true,
});
const truncatedRequestReport = requestDiagnosticFailureReport([
  requestDiagnosticEvent(requestDiagnosticTitle, truncatedRequestPayload),
]);
assert.equal(truncatedRequestReport.status, "failed");
assert.ok(reporterOutput.includes("checkpoint=policy_requests failure_count=4 truncated=true failures=content_api:xhr:subresource:connection:2:outside_action:GET:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable,document:document:navigation:blocked_response_policy:1:navigation:GET:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable\n"));

const equalTruncatedRequestReport = requestDiagnosticFailureReport([
  requestDiagnosticEvent(requestDiagnosticTitle, requestDiagnosticPayload({ truncated: true })),
]);
assert.equal(equalTruncatedRequestReport.status, "failed");
assert.ok(reporterOutput.includes("failure_count=3 truncated=true failures=content_api:xhr:subresource:connection:2:outside_action:GET:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable,document:document:navigation:blocked_response_policy:1:navigation:GET:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable\n"));

const requestEightFailuresPayload = requestDiagnosticPayload({
  failure_count: 8,
  failures: Array.from({ length: 8 }, (_, index) => requestFailureEntry({
    family: ["home_page", "auth_api", "content_api", "tournament_api", "profile_api", "other_api", "next_static", "next_runtime"][index],
    resource_type: "xhr",
    is_navigation: index === 0,
    failure: "other",
    count: 1,
    ownership: ["captured_active", "captured_closed", "started_during_navigation", "started_during_page_close", "outside_action", "navigation", "untracked", "captured_active"][index],
    method: ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "other"][index],
  })),
});
const eightFailureReport = requestDiagnosticFailureReport([
  requestDiagnosticEvent(requestDiagnosticTitle, requestEightFailuresPayload),
]);
assert.equal(eightFailureReport.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-request-failure-safe\]/gu) ?? []).length, 1);
assert.ok(reporterOutput.includes("failure_count=8 truncated=false"));
assert.ok(reporterOutput.includes("home_page:xhr:navigation:other:1:captured_active:GET:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable"));
assert.ok(reporterOutput.includes("next_runtime:xhr:subresource:other:1:captured_active:other:none:not_applicable:not_applicable:unavailable:unavailable:not_applicable"));

const worstCaseRequestPayload = requestDiagnosticPayload({
  failure_count: 255,
  failures: Array.from({ length: 8 }, (_, index) => requestFailureEntry({
    family: ["external_origin", "tournament_api", "profile_api", "content_api", "auth_api", "other_api", "next_static", "document"][index],
    resource_type: index % 2 === 0 ? "stylesheet" : "document",
    is_navigation: index === 5,
    failure: "blocked_response_policy",
    count: index === 0 ? 248 : 1,
    ownership: ["started_during_navigation", "started_during_page_close", "captured_active", "captured_closed", "outside_action", "navigation", "untracked", "started_during_navigation"][index],
    method: "OPTIONS",
    departure_checkpoint: "match_schedule_no_refetch_check",
    departure_action: "navigation",
    departure_result: "unavailable",
    page_relation: "other_page",
    frame_relation: "main_frame",
    target_relation: "source_and_target_family_match",
  })),
});
const worstCaseRequestLine = requestDiagnosticLine(worstCaseRequestPayload);
assert.equal(Buffer.byteLength(worstCaseRequestLine, "utf8"), 3433);
const worstCaseRequestReport = requestDiagnosticFailureReport([
  { title: requestDiagnosticTitle, chunk: worstCaseRequestLine },
]);
assert.equal(worstCaseRequestReport.status, "failed");
assert.equal((reporterOutput.match(/\[candidate-request-failure-safe\]/gu) ?? []).length, 1);
assert.ok(reporterOutput.includes("failure_count=255 truncated=false"));
assert.ok(reporterOutput.includes("external_origin:stylesheet:subresource:blocked_response_policy:248:started_during_navigation:OPTIONS:match_schedule_no_refetch_check:navigation:unavailable:other_page:main_frame:source_and_target_family_match"));

const requestCapReport = requestDiagnosticFailureReport([
  { title: requestDiagnosticTitle, chunk: validRequestLine.repeat(4) },
  { title: requestDiagnosticTitle, chunk: validRequestLine },
]);
assert.equal(requestCapReport.status, "failed");
const cappedRequestLines = reporterOutput.split("\n")
  .filter((line) => line.startsWith("[candidate-request-failure-safe]"));
assert.equal(cappedRequestLines.length, 4);
assert.ok(cappedRequestLines.every((line) => `${line}\n` === requestSafeLine));

const oversizedRequestLine = requestDiagnosticLineAtBytes(requestDiagnosticPayload(), 3585);
assert.equal(Buffer.byteLength(oversizedRequestLine, "utf8"), 3585);
const invalidRequestPayload = (mutate) => {
  const payload = JSON.parse(JSON.stringify(requestDiagnosticPayload()));
  mutate(payload);
  return requestDiagnosticEvent(requestDiagnosticTitle, payload);
};
const invalidRequestEvents = [
  { title: requestDiagnosticTitle, chunk: `${requestDiagnosticPrefix}{malformed-json}\n` },
  { title: requestDiagnosticTitle, chunk: `${validRequestLine.trimEnd()}\r\n` },
  { title: requestDiagnosticTitle, chunk: oversizedRequestLine },
  invalidRequestPayload((payload) => {
    payload.private_path = "/private/request-token";
    payload.request_url = "https://private.invalid/private-token";
    payload.body = "PRIVATE_REQUEST_BODY";
    payload.error = "PRIVATE_REQUEST_ERROR";
  }),
  invalidRequestPayload((payload) => { payload.project = "pixel-5-chromium"; }),
  invalidRequestPayload((payload) => { payload.journey = "candidate:artifact-identity"; }),
  invalidRequestPayload((payload) => { payload.checkpoint = "private-checkpoint"; }),
  invalidRequestPayload((payload) => { payload.failure_count = 0; }),
  invalidRequestPayload((payload) => { payload.failure_count = 256; }),
  invalidRequestPayload((payload) => { payload.failure_count = -1; }),
  invalidRequestPayload((payload) => { payload.failure_count = true; }),
  invalidRequestPayload((payload) => { payload.failure_count = 1.5; }),
  invalidRequestPayload((payload) => { payload.truncated = "false"; }),
  invalidRequestPayload((payload) => { payload.failures = []; payload.failure_count = 1; }),
  invalidRequestPayload((payload) => {
    payload.failures = Array.from({ length: 9 }, () => ({ ...payload.failures[0], count: 1 }));
    payload.failure_count = 9;
  }),
  invalidRequestPayload((payload) => { payload.failure_count = 4; }),
  invalidRequestPayload((payload) => { payload.truncated = true; payload.failure_count = 2; }),
  invalidRequestPayload((payload) => { payload.failures[0].family = "private_family"; }),
  invalidRequestPayload((payload) => { payload.failures[0].resource_type = "private_resource"; }),
  invalidRequestPayload((payload) => { payload.failures[0].is_navigation = "true"; }),
  invalidRequestPayload((payload) => { payload.failures[0].failure = "private_error"; }),
  invalidRequestPayload((payload) => { payload.failures[0].ownership = "private_ownership"; }),
  invalidRequestPayload((payload) => { payload.failures[0].method = "get"; }),
  invalidRequestPayload((payload) => { payload.failures[0].departure_checkpoint = "private_checkpoint"; }),
  invalidRequestPayload((payload) => { payload.failures[0].departure_action = "private_action"; }),
  invalidRequestPayload((payload) => { payload.failures[0].departure_result = "private_result"; }),
  invalidRequestPayload((payload) => { payload.failures[0].page_relation = "private_page"; }),
  invalidRequestPayload((payload) => { payload.failures[0].frame_relation = "private_frame"; }),
  invalidRequestPayload((payload) => { payload.failures[0].target_relation = "private_target"; }),
  invalidRequestPayload((payload) => { payload.failures[0].departure_action = "navigation"; }),
  invalidRequestPayload((payload) => { payload.failures[0].departure_result = "active"; }),
  invalidRequestPayload((payload) => { payload.failures[0].target_relation = "unknown"; }),
  invalidRequestPayload((payload) => {
    payload.failures[0].departure_checkpoint = "tournament_hard_reload";
    payload.failures[0].departure_action = "not_applicable";
    payload.failures[0].departure_result = "completed";
    payload.failures[0].target_relation = "target_family_match";
  }),
  invalidRequestPayload((payload) => {
    payload.failures[0].departure_checkpoint = "unavailable";
    payload.failures[0].departure_action = "navigation";
    payload.failures[0].departure_result = "failed";
    payload.failures[0].target_relation = "not_applicable";
  }),
  invalidRequestPayload((payload) => { delete payload.failures[0].ownership; }),
  invalidRequestPayload((payload) => { delete payload.failures[0].departure_action; }),
  invalidRequestPayload((payload) => { payload.failures[0].count = 0; }),
  invalidRequestPayload((payload) => { payload.failures[0].count = 256; }),
  invalidRequestPayload((payload) => { payload.failures[0].count = -1; }),
  invalidRequestPayload((payload) => { payload.failures[0].count = true; }),
  invalidRequestPayload((payload) => { payload.failures[0].private_url = "https://private.invalid/path"; }),
  requestDiagnosticEvent("candidate:user-workflow@desktop-chromium", requestDiagnosticPayload()),
  requestDiagnosticEvent("candidate:public-content-rendering@pixel-5-chromium", {
    ...requestDiagnosticPayload(), project: "pixel-5-chromium", journey: "candidate:artifact-identity",
  }),
];
const rejectedRequestReport = captureReport(allPassed, "passed", invalidRequestEvents);
assert.equal(rejectedRequestReport.status, "passed");
assert.equal((reporterOutput.match(/\[candidate-request-failure-safe\]/gu) ?? []).length, 0);
assert.doesNotMatch(reporterOutput, /\[candidate-request-failure-diagnostic\] |private\.invalid|private-token|PRIVATE_REQUEST_BODY|PRIVATE_REQUEST_ERROR|private_checkpoint|private_family|private_resource/u);
assert.doesNotMatch(JSON.stringify(rejectedRequestReport), /\[candidate-request-failure-diagnostic\]|private\.invalid|private-token|PRIVATE_REQUEST_BODY|PRIVATE_REQUEST_ERROR/u);

const profileSelectionDiagnosticPrefix = "[candidate-profile-selection-diagnostic] ";
const profileSelectionTitle = "candidate:user-workflow@desktop-chromium";
const profileSelectionPayload = (overrides = {}) => ({
  project: "desktop-chromium",
  journey: "candidate:user-workflow",
  checkpoint: "hero_selection",
  pool_count: 7,
  pool_membership: [true, false, true],
  locator_counts: [1, 1, 1],
  selected_flags: [false, true, false],
  selected_badge_count: 1,
  ...overrides,
});
const profileSelectionLine = (payload) => `${profileSelectionDiagnosticPrefix}${JSON.stringify(payload)}\n`;
const profileSelectionEvent = (payload, title = profileSelectionTitle) => ({
  title,
  chunk: profileSelectionLine(payload),
});
const profileSelectionLineAtBytes = (payload, byteLength) => {
  const line = profileSelectionLine(payload);
  const padding = byteLength - Buffer.byteLength(line, "utf8");
  assert.ok(padding >= 0);
  return `${line.slice(0, -1)}${" ".repeat(padding)}\n`;
};
const profileSelectionSafeLine = "[candidate-profile-selection-safe] journey=candidate:user-workflow@desktop-chromium"
  + " checkpoint=hero_selection pool_count=7 pool_membership=true,false,true"
  + " locator_counts=1,1,1 selected_flags=false,true,false selected_badge_count=1\n";
const validProfileSelectionLine = profileSelectionLine(profileSelectionPayload());
const profileSplitBytes = Buffer.from(validProfileSelectionLine, "utf8");
const profileSplitAt = Math.floor(profileSplitBytes.length / 2);
const profileSplitReport = captureReport(allPassed, "passed", [
  { title: profileSelectionTitle, chunk: profileSplitBytes.subarray(0, profileSplitAt) },
  { title: profileSelectionTitle, chunk: profileSplitBytes.subarray(profileSplitAt) },
]);
assert.equal(profileSplitReport.status, "passed");
assert.equal((reporterOutput.match(/\[candidate-profile-selection-safe\]/gu) ?? []).length, 1);
assert.ok(reporterOutput.includes(profileSelectionSafeLine));
assert.doesNotMatch(reporterOutput, /\[candidate-profile-selection-diagnostic\] /u);
assert.doesNotMatch(JSON.stringify(profileSplitReport), /\[candidate-profile-selection-diagnostic\]/u);

const unavailableProfileReport = captureReport(allPassed, "passed", [profileSelectionEvent(profileSelectionPayload({
  pool_count: "unavailable",
  pool_membership: "unavailable",
  locator_counts: "unavailable",
  selected_flags: ["unavailable", "unavailable", "unavailable"],
  selected_badge_count: "unavailable",
}))]);
assert.equal(unavailableProfileReport.status, "passed");
assert.ok(reporterOutput.includes(
  "checkpoint=hero_selection pool_count=unavailable pool_membership=unavailable locator_counts=unavailable selected_flags=unavailable,unavailable,unavailable selected_badge_count=unavailable\n",
));

const partialProfileReport = captureReport(allPassed, "passed", [profileSelectionEvent(profileSelectionPayload({
  pool_count: 0,
  pool_membership: [false, false, false],
  locator_counts: [1, 0, 2],
  selected_flags: [true, "unavailable", "unavailable"],
  selected_badge_count: "unavailable",
}))]);
assert.equal(partialProfileReport.status, "passed");
assert.ok(reporterOutput.includes(
  "pool_count=0 pool_membership=false,false,false locator_counts=1,0,2 selected_flags=true,unavailable,unavailable selected_badge_count=unavailable\n",
));

const maximumProfileReport = captureReport(allPassed, "passed", [profileSelectionEvent(profileSelectionPayload({
  pool_count: 12,
  pool_membership: "unavailable",
  locator_counts: [8, 1, 1],
  selected_flags: ["unavailable", false, true],
  selected_badge_count: 3,
}))]);
assert.equal(maximumProfileReport.status, "passed");
assert.ok(reporterOutput.includes(
  "pool_count=12 pool_membership=unavailable locator_counts=8,1,1 selected_flags=unavailable,false,true selected_badge_count=3\n",
));

const exactLimitProfileLine = profileSelectionLineAtBytes(profileSelectionPayload(), 512);
assert.equal(Buffer.byteLength(exactLimitProfileLine, "utf8"), 512);
const exactLimitProfileReport = captureReport(allPassed, "passed", [{
  title: profileSelectionTitle,
  chunk: exactLimitProfileLine,
}]);
assert.equal(exactLimitProfileReport.status, "passed");
assert.ok(reporterOutput.includes(profileSelectionSafeLine));

const profileSelectionCapReport = captureReport(allPassed, "passed", [{
  title: profileSelectionTitle,
  chunk: validProfileSelectionLine.repeat(2),
}, profileSelectionEvent(profileSelectionPayload({ selected_flags: [true, false, false] }))]);
assert.equal(profileSelectionCapReport.status, "passed");
assert.equal((reporterOutput.match(/\[candidate-profile-selection-safe\]/gu) ?? []).length, 1);
assert.ok(reporterOutput.includes(profileSelectionSafeLine));

const oversizedProfileSelectionLine = profileSelectionLineAtBytes(profileSelectionPayload(), 513);
assert.equal(Buffer.byteLength(oversizedProfileSelectionLine, "utf8"), 513);
const invalidProfileSelectionPayload = (mutate) => {
  const payload = JSON.parse(JSON.stringify(profileSelectionPayload()));
  mutate(payload);
  return profileSelectionEvent(payload);
};
const invalidProfileSelectionEvents = [
  { title: profileSelectionTitle, chunk: `${profileSelectionDiagnosticPrefix}{malformed-json}\n` },
  { title: profileSelectionTitle, chunk: `${validProfileSelectionLine.trimEnd()}\r\n` },
  { title: profileSelectionTitle, chunk: oversizedProfileSelectionLine },
  invalidProfileSelectionPayload((payload) => {
    payload.hero_name = "PRIVATE_HERO_NAME";
    payload.raw_dom = "PRIVATE_DOM_TEXT";
    payload.response_body = "PRIVATE_PROFILE_BODY";
    payload.session_token = "PRIVATE_PROFILE_TOKEN";
  }),
  invalidProfileSelectionPayload((payload) => { payload.project = "pixel-5-chromium"; }),
  invalidProfileSelectionPayload((payload) => { payload.journey = "candidate:artifact-identity"; }),
  invalidProfileSelectionPayload((payload) => { payload.checkpoint = "private-checkpoint"; }),
  invalidProfileSelectionPayload((payload) => { payload.pool_count = 13; }),
  invalidProfileSelectionPayload((payload) => { payload.pool_count = -1; }),
  invalidProfileSelectionPayload((payload) => { payload.pool_count = true; }),
  invalidProfileSelectionPayload((payload) => { payload.pool_count = 1.5; }),
  invalidProfileSelectionPayload((payload) => { payload.pool_membership = [true, false]; }),
  invalidProfileSelectionPayload((payload) => { payload.pool_membership = [true, false, true, false]; }),
  invalidProfileSelectionPayload((payload) => { payload.pool_membership = [true, "false", false]; }),
  invalidProfileSelectionPayload((payload) => { payload.pool_count = 1; payload.pool_membership = [true, true, false]; }),
  invalidProfileSelectionPayload((payload) => { payload.pool_count = "unavailable"; }),
  invalidProfileSelectionPayload((payload) => { payload.locator_counts = [1, 1]; }),
  invalidProfileSelectionPayload((payload) => { payload.locator_counts = [1, 1, 1, 1]; }),
  invalidProfileSelectionPayload((payload) => { payload.locator_counts = [1, -1, 1]; }),
  invalidProfileSelectionPayload((payload) => { payload.locator_counts = [1, 9, 1]; }),
  invalidProfileSelectionPayload((payload) => { payload.locator_counts = [1, 1.5, 1]; }),
  invalidProfileSelectionPayload((payload) => { payload.locator_counts = [1, true, 1]; }),
  invalidProfileSelectionPayload((payload) => { payload.selected_flags = [true, false]; }),
  invalidProfileSelectionPayload((payload) => { payload.selected_flags = [true, false, false, true]; }),
  invalidProfileSelectionPayload((payload) => { payload.selected_flags = "unavailable"; }),
  invalidProfileSelectionPayload((payload) => { payload.selected_flags = [true, "selected", false]; }),
  invalidProfileSelectionPayload((payload) => { payload.locator_counts = [1, 0, 1]; payload.selected_flags = [true, false, true]; }),
  invalidProfileSelectionPayload((payload) => { payload.locator_counts = "unavailable"; }),
  invalidProfileSelectionPayload((payload) => {
    payload.locator_counts = "unavailable";
    payload.selected_flags = ["unavailable", "unavailable", "unavailable"];
  }),
  invalidProfileSelectionPayload((payload) => { payload.selected_badge_count = -1; }),
  invalidProfileSelectionPayload((payload) => { payload.selected_badge_count = 4; }),
  invalidProfileSelectionPayload((payload) => { payload.selected_badge_count = true; }),
  profileSelectionEvent(profileSelectionPayload(), "candidate:artifact-identity@desktop-chromium"),
  profileSelectionEvent({ ...profileSelectionPayload(), project: "pixel-5-chromium" }),
];
const rejectedProfileSelectionReport = captureReport(allPassed, "passed", invalidProfileSelectionEvents);
assert.equal(rejectedProfileSelectionReport.status, "passed");
assert.equal((reporterOutput.match(/\[candidate-profile-selection-safe\]/gu) ?? []).length, 0);
assert.doesNotMatch(reporterOutput, /\[candidate-profile-selection-diagnostic\] |PRIVATE_HERO_NAME|PRIVATE_DOM_TEXT|PRIVATE_PROFILE_BODY|PRIVATE_PROFILE_TOKEN|private-checkpoint/u);
assert.doesNotMatch(JSON.stringify(rejectedProfileSelectionReport), /\[candidate-profile-selection-diagnostic\]|PRIVATE_HERO_NAME|PRIVATE_DOM_TEXT|PRIVATE_PROFILE_BODY|PRIVATE_PROFILE_TOKEN/u);

const apiStatusDiagnosticPrefix = "[candidate-api-status-diagnostic] ";
const apiStatusTitle = "candidate:user-workflow@desktop-chromium";
const apiStatusOperations = [
  "tournament_create",
  "registration_open",
  "invite_create",
  "organizer_join",
  "invite_claim",
  "helper_join",
  "registration_close",
  "ready_check_start",
  "ready_check_vote",
  "ready_check_close",
  "captain_round_start",
  "auto_assignment_enqueue",
  "auto_assignment_poll",
  "auto_assignment_publish",
  "auto_assignment_lock",
  "bracket_summary",
  "match_schedule",
  "final_tournament_read",
  "final_bracket_read",
];
const apiStatusPayload = (overrides = {}) => ({
  project: "desktop-chromium",
  journey: "candidate:user-workflow",
  operation: "tournament_create",
  expected_status: 201,
  actual_status: 409,
  ...overrides,
});
const apiStatusLine = (payload) => `${apiStatusDiagnosticPrefix}${JSON.stringify(payload)}\n`;
const apiStatusEvent = (payload, title = apiStatusTitle) => ({ title, chunk: apiStatusLine(payload) });
const apiStatusLineAtBytes = (payload, byteLength) => {
  const line = apiStatusLine(payload);
  const padding = byteLength - Buffer.byteLength(line, "utf8");
  assert.ok(padding >= 0);
  return `${line.slice(0, -1)}${" ".repeat(padding)}\n`;
};
const apiStatusSafeLine = "[candidate-api-status-safe] journey=candidate:user-workflow@desktop-chromium"
  + " project=desktop-chromium operation=tournament_create expected_status=201 actual_status=409\n";
const validApiStatusLine = apiStatusLine(apiStatusPayload());
const apiStatusSplitBytes = Buffer.from(validApiStatusLine, "utf8");
const apiStatusSplitAt = Math.floor(apiStatusSplitBytes.length / 2);
const apiStatusSplitReport = captureReport(allPassed, "passed", [
  { title: apiStatusTitle, chunk: apiStatusSplitBytes.subarray(0, apiStatusSplitAt) },
  { title: apiStatusTitle, chunk: apiStatusSplitBytes.subarray(apiStatusSplitAt) },
]);
assert.equal(apiStatusSplitReport.status, "passed");
assert.equal((reporterOutput.match(/\[candidate-api-status-safe\]/gu) ?? []).length, 1);
assert.ok(reporterOutput.includes(apiStatusSafeLine));
assert.doesNotMatch(reporterOutput, /\[candidate-api-status-diagnostic\] /u);
assert.doesNotMatch(JSON.stringify(apiStatusSplitReport), /\[candidate-api-status-diagnostic\]/u);

for (const operation of apiStatusOperations) {
  const operationReport = captureReport(allPassed, "passed", [apiStatusEvent(apiStatusPayload({ operation }))]);
  assert.equal(operationReport.status, "passed");
  assert.equal((reporterOutput.match(/\[candidate-api-status-safe\]/gu) ?? []).length, 1);
  assert.ok(reporterOutput.includes(`operation=${operation} expected_status=201 actual_status=409`));
}

const statusBoundariesReport = captureReport(allPassed, "passed", [apiStatusEvent(apiStatusPayload({
  expected_status: 100,
  actual_status: 599,
}))]);
assert.equal(statusBoundariesReport.status, "passed");
assert.ok(reporterOutput.includes("expected_status=100 actual_status=599\n"));

const exactLimitApiStatusLine = apiStatusLineAtBytes(apiStatusPayload(), 512);
assert.equal(Buffer.byteLength(exactLimitApiStatusLine, "utf8"), 512);
const exactLimitApiStatusReport = captureReport(allPassed, "passed", [{
  title: apiStatusTitle,
  chunk: exactLimitApiStatusLine,
}]);
assert.equal(exactLimitApiStatusReport.status, "passed");
assert.ok(reporterOutput.includes(apiStatusSafeLine));

const apiStatusCapReport = captureReport(allPassed, "passed", [
  { title: apiStatusTitle, chunk: `${validApiStatusLine}${apiStatusLine(apiStatusPayload({ operation: "bracket_summary" }))}` },
  apiStatusEvent(apiStatusPayload({ operation: "final_bracket_read" })),
]);
assert.equal(apiStatusCapReport.status, "passed");
assert.equal((reporterOutput.match(/\[candidate-api-status-safe\]/gu) ?? []).length, 1);
assert.ok(reporterOutput.includes(apiStatusSafeLine));

const oversizedApiStatusLine = apiStatusLineAtBytes(apiStatusPayload(), 513);
assert.equal(Buffer.byteLength(oversizedApiStatusLine, "utf8"), 513);
const invalidApiStatusPayload = (mutate) => {
  const payload = JSON.parse(JSON.stringify(apiStatusPayload()));
  mutate(payload);
  return apiStatusEvent(payload);
};
const invalidApiStatusEvents = [
  { title: apiStatusTitle, chunk: `${apiStatusDiagnosticPrefix}{malformed-json}\n` },
  { title: apiStatusTitle, chunk: `${validApiStatusLine.trimEnd()}\r\n` },
  { title: apiStatusTitle, chunk: oversizedApiStatusLine },
  invalidApiStatusPayload((payload) => {
    payload.private_path = "/private/api-route";
    payload.request_url = "https://private.invalid/private-token";
    payload.error = "PRIVATE_API_ERROR";
    payload.body = "PRIVATE_API_BODY";
  }),
  invalidApiStatusPayload((payload) => { payload.project = "pixel-5-chromium"; }),
  invalidApiStatusPayload((payload) => { payload.journey = "candidate:artifact-identity"; }),
  invalidApiStatusPayload((payload) => { payload.operation = "private_operation"; }),
  invalidApiStatusPayload((payload) => { payload.expected_status = 99; }),
  invalidApiStatusPayload((payload) => { payload.expected_status = 600; }),
  invalidApiStatusPayload((payload) => { payload.expected_status = true; }),
  invalidApiStatusPayload((payload) => { payload.expected_status = 201.5; }),
  invalidApiStatusPayload((payload) => { payload.expected_status = "201"; }),
  invalidApiStatusPayload((payload) => { payload.actual_status = 99; }),
  invalidApiStatusPayload((payload) => { payload.actual_status = 600; }),
  invalidApiStatusPayload((payload) => { payload.actual_status = false; }),
  invalidApiStatusPayload((payload) => { delete payload.expected_status; }),
  invalidApiStatusPayload((payload) => { payload.checkpoint = "private-checkpoint"; }),
  apiStatusEvent(apiStatusPayload(), "candidate:artifact-identity@desktop-chromium"),
  apiStatusEvent({ ...apiStatusPayload(), project: "pixel-5-chromium" }),
];
const rejectedApiStatusReport = captureReport(allPassed, "passed", invalidApiStatusEvents);
assert.equal(rejectedApiStatusReport.status, "passed");
assert.equal((reporterOutput.match(/\[candidate-api-status-safe\]/gu) ?? []).length, 0);
assert.doesNotMatch(reporterOutput, /\[candidate-api-status-diagnostic\] |private\.invalid|private-token|PRIVATE_API_ERROR|PRIVATE_API_BODY|private-checkpoint/u);
assert.doesNotMatch(JSON.stringify(rejectedApiStatusReport), /\[candidate-api-status-diagnostic\]|private\.invalid|private-token|PRIVATE_API_ERROR|PRIVATE_API_BODY/u);

const settleCandidateLifecycle = Reporter.settleCandidateLifecycle;
assert.equal(typeof settleCandidateLifecycle, "function");
const createCandidateRequestCancellationTracker = Reporter.createCandidateRequestCancellationTracker;
assert.equal(typeof createCandidateRequestCancellationTracker, "function");
const candidateOrigin = "https://candidate.local.test:8443";

const metadataHelperStart = candidateAcceptanceSource.indexOf("function candidateRequestMethod(");
const routeHelperStart = candidateAcceptanceSource.indexOf("function candidatePolicyRouteFamilyFromUrl(");
const routeHelperEnd = candidateAcceptanceSource.indexOf("function candidatePolicyRouteFamilyFromPage(");
assert.ok(metadataHelperStart >= 0 && metadataHelperStart < requestLedgerHelperStart
  && routeHelperStart >= 0 && routeHelperStart < routeHelperEnd);
const compiledTournamentListRscHelpers = typescript.transpileModule([
  candidateAcceptanceSource.slice(routeHelperStart, routeHelperEnd),
  candidateAcceptanceSource.slice(metadataHelperStart, requestLedgerHelperStart),
  rscFetchHelperSource,
].join("\n"), {
  compilerOptions: { target: typescript.ScriptTarget.ES2022 },
}).outputText;
const createTournamentListRscHelpers = new Function(
  "origin",
  "console",
  `${compiledTournamentListRscHelpers}; return {
    metadata: candidateRequestDiagnosticMetadata,
    record: recordCandidateTournamentListRscFailure,
    assertHealthy: assertCandidateTournamentListRscHealthy,
  };`,
);
const tournamentListRscHelpers = createTournamentListRscHelpers(candidateOrigin, { info: () => undefined });
const makeTournamentListRscRequest = (pathname = "/tournaments", headers = { rsc: "1", "next-router-prefetch": "1" }, overrides = {}) => ({
  url: () => `${candidateOrigin}${pathname}?_rsc=synthetic`,
  method: () => "GET",
  resourceType: () => "fetch",
  headers: () => headers,
  isNavigationRequest: () => false,
  ...overrides,
});
const healthyTournamentEvidence = () => ({
  tournamentListRscFailureCount: 0,
  tournamentListRscFailureEventCount: 0,
  tournamentListRscExpectedCancellationCount: 0,
  tournamentListRscCapturedDrainFailureCount: 0,
  tournamentListRscOutsideDrainFailureCount: 0,
  tournamentListRscFailuresTruncated: false,
  tournamentListRscFailureDiagnosticEmitted: false,
  policyRequestFailureCount: 0,
  activeRscDrainByPage: new WeakMap(),
  activeDeparturesByPage: new WeakMap(),
  activeDepartureScopes: new Set(),
  requestDiagnosticMetadata: new WeakMap(),
});
const successfulTournamentEvidence = healthyTournamentEvidence();
assert.doesNotThrow(() => tournamentListRscHelpers.assertHealthy(successfulTournamentEvidence),
  "a normally finished RSC request never enters the requestfailed-only counter");
assert.equal(successfulTournamentEvidence.tournamentListRscFailureCount, 0);
for (const unrelatedRequest of [
  makeTournamentListRscRequest("/tournaments/fixture"),
  makeTournamentListRscRequest("/patches/fixed"),
  makeTournamentListRscRequest("/tournaments", { rsc: "1" }, { method: () => "POST" }),
  makeTournamentListRscRequest("/tournaments", { rsc: "1" }, { resourceType: () => "document" }),
  makeTournamentListRscRequest("/tournaments", { rsc: "1" }, {
    url: () => "https://other.invalid/tournaments?_rsc=synthetic",
  }),
]) {
  tournamentListRscHelpers.record(successfulTournamentEvidence, unrelatedRequest, false);
}
assert.equal(successfulTournamentEvidence.tournamentListRscFailureCount, 0,
  "only same-origin exact-path GET fetch RSC failures enter the dedicated counter");
const expectedCancellationEvidence = healthyTournamentEvidence();
const expectedCancellationPage = Object.freeze({ kind: "expected-prefetch-owner" });
const expectedPrefetch = makeTournamentListRscRequest();
const expectedCancellationTracker = createCandidateRequestCancellationTracker(candidateOrigin);
assert.equal(expectedCancellationTracker.requestStarted(expectedCancellationPage, expectedPrefetch, {
  url: expectedPrefetch.url(),
  isNavigation: false,
  method: "GET",
  resourceType: "fetch",
  rscHeader: "1",
  prefetchTier: "1",
  hasSegmentPrefetch: true,
  hasStateTree: false,
}), true);
expectedCancellationEvidence.requestDiagnosticMetadata.set(expectedPrefetch, { requestPage: expectedCancellationPage });
const expectedCancellation = expectedCancellationTracker.isExpectedCancellation(
  expectedPrefetch,
  "chromium",
  "net::ERR_ABORTED",
);
assert.equal(expectedCancellation, true, "the fixture models the existing recognized optional-prefetch cancellation");
tournamentListRscHelpers.record(expectedCancellationEvidence, expectedPrefetch, expectedCancellation);
assert.doesNotThrow(() => tournamentListRscHelpers.assertHealthy(expectedCancellationEvidence),
  "a recognized optional prefetch cancellation outside a captured strict snapshot is not a request failure");
assert.deepEqual({
  fatal: expectedCancellationEvidence.tournamentListRscFailureCount,
  expected: expectedCancellationEvidence.tournamentListRscExpectedCancellationCount,
  policy: expectedCancellationEvidence.policyRequestFailureCount,
}, { fatal: 0, expected: 1, policy: 0 });

const capturedCancellationEvidence = healthyTournamentEvidence();
const capturedPage = Object.freeze({ kind: "captured-prefetch-owner" });
const capturedPrefetch = makeTournamentListRscRequest();
const capturedObservation = { pendingSnapshotRequests: new WeakSet([capturedPrefetch]) };
capturedCancellationEvidence.activeRscDrainByPage.set(capturedPage, capturedObservation);
capturedCancellationEvidence.requestDiagnosticMetadata.set(capturedPrefetch, { requestPage: capturedPage });
tournamentListRscHelpers.record(capturedCancellationEvidence, capturedPrefetch, true);
assert.equal(capturedCancellationEvidence.tournamentListRscFailureCount, 1,
  "the same cancellation remains fatal when this exact request was captured in the active page snapshot");
assert.equal(capturedCancellationEvidence.tournamentListRscCapturedDrainFailureCount, 1);
assert.equal(capturedCancellationEvidence.tournamentListRscExpectedCancellationCount, 0);
assert.throws(() => tournamentListRscHelpers.assertHealthy(capturedCancellationEvidence),
  /Candidate tournament-list RSC request failed/u);

const diagnosticEvidence = healthyTournamentEvidence();
const diagnosticPage = Object.freeze({ kind: "diagnostic-request-owner" });
const resetPrefetch = makeTournamentListRscRequest();
const resetTracker = createCandidateRequestCancellationTracker(candidateOrigin);
assert.equal(resetTracker.requestStarted(diagnosticPage, resetPrefetch, {
  url: resetPrefetch.url(),
  isNavigation: false,
  method: "GET",
  resourceType: "fetch",
  rscHeader: "1",
  prefetchTier: "1",
  hasSegmentPrefetch: true,
  hasStateTree: false,
}), true);
assert.equal(resetTracker.isExpectedCancellation(resetPrefetch, "chromium", "net::ERR_CONNECTION_RESET"), false,
  "a real connection reset does not satisfy the existing cancellation classifier");
diagnosticEvidence.requestDiagnosticMetadata.set(resetPrefetch, { requestPage: diagnosticPage });
diagnosticEvidence.policyRequestFailureCount = 1;
tournamentListRscHelpers.record(diagnosticEvidence, resetPrefetch, false);
const diagnosticLines = [];
const diagnosticTools = createTournamentListRscHelpers(candidateOrigin, {
  info: (prefix, payload) => diagnosticLines.push([prefix, JSON.parse(payload)]),
});
assert.throws(() => diagnosticTools.assertHealthy(diagnosticEvidence),
  /Candidate tournament-list RSC request failed/u,
  "a TLS/reset-style browser failure remains fatal and is diagnosed at the direct assertion");
assert.equal(diagnosticLines.length, 1);
assert.deepEqual({
  prefix: diagnosticLines[0][0],
  phase: diagnosticLines[0][1].phase,
  category: diagnosticLines[0][1].category,
  failure_count: diagnosticLines[0][1].failure_count,
  policy_failure_count: diagnosticLines[0][1].policy_failure_count,
}, {
  prefix: "[candidate-tournament-list-rsc-failure-diagnostic] ",
  phase: "outside_captured_drain",
  category: "unexpected_request_failure",
  failure_count: 1,
  policy_failure_count: 1,
});
assert.doesNotMatch(JSON.stringify(diagnosticLines), /candidate\.local\.test|_rsc=synthetic|ERR_CONNECTION_RESET|next-router-prefetch/u,
  "the direct route-health diagnostic contains no URL, browser error, or header data");

const unownedCancellationEvidence = healthyTournamentEvidence();
const unownedPage = Object.freeze({ kind: "missing-diagnostic-owner" });
const unownedRequest = makeTournamentListRscRequest();
const unownedTracker = createCandidateRequestCancellationTracker(candidateOrigin);
assert.equal(unownedTracker.requestStarted(unownedPage, unownedRequest, {
  url: unownedRequest.url(),
  isNavigation: false,
  method: "GET",
  resourceType: "fetch",
  rscHeader: "1",
  prefetchTier: "1",
  hasSegmentPrefetch: true,
  hasStateTree: false,
}), true);
const unownedExpectedCancellation = unownedTracker.isExpectedCancellation(
  unownedRequest,
  "chromium",
  "net::ERR_ABORTED",
);
assert.equal(unownedExpectedCancellation, true);
tournamentListRscHelpers.record(unownedCancellationEvidence, unownedRequest, unownedExpectedCancellation);
assert.throws(() => tournamentListRscHelpers.assertHealthy(unownedCancellationEvidence),
  /Candidate tournament-list RSC request failed/u,
  "a classified cancellation without the request's page owner cannot bypass the strict route counter");

for (const [duringNavigation, hasStateTree] of [[false, false], [true, false], [true, true]]) {
  const evidence = {
    ...healthyTournamentEvidence(),
    project: "pixel-5-chromium",
    journey: "candidate:anonymous-public-routes",
  };
  const page = Object.freeze({ kind: "ordinary-flight-owner" });
  const request = makeTournamentListRscRequest("/tournaments", {
    rsc: "1",
    ...(hasStateTree ? { "next-router-state-tree": "PRIVATE_TREE" } : {}),
  });
  const tracker = createCandidateRequestCancellationTracker(candidateOrigin);
  const scope = duringNavigation ? tracker.beginOwnedAction(page, "navigation") : null;
  assert.equal(tracker.requestStarted(page, request, {
    url: request.url(),
    isNavigation: false,
    method: "GET",
    resourceType: "fetch",
    rscHeader: "1",
    prefetchTier: null,
    hasSegmentPrefetch: false,
    hasStateTree,
  }), true);
  assert.equal(tracker.failureOwnership(request), duringNavigation ? "started_during_navigation" : "outside_action");
  const expected = tracker.isExpectedCancellation(request, "chromium", "net::ERR_ABORTED");
  assert.equal(expected, false, "an ordinary RSC request without strict prefetch metadata is not exempt");
  const departure = { tournamentLinkPhase: "activation" };
  evidence.activeDeparturesByPage.set(duringNavigation ? page : {}, departure);
  evidence.activeDepartureScopes.add(departure);
  evidence.requestDiagnosticMetadata.set(request, tournamentListRscHelpers.metadata(evidence, page, request));
  departure.tournamentLinkPhase = "destination";
  const lines = [];
  const helpers = createTournamentListRscHelpers(candidateOrigin, {
    info: (prefix, payload) => lines.push(`${prefix}${payload}\n`),
  });
  helpers.record(evidence, request, expected);
  assert.equal(evidence.tournamentListRscOutsideDrainFailureCount, 1);
  assert.equal(evidence.tournamentListRscExpectedCancellationCount, 0);
  assert.throws(() => helpers.assertHealthy(evidence), /Candidate tournament-list RSC request failed/u);
  assert.equal(lines.length, 1);
  const title = `${evidence.journey}@${evidence.project}`;
  const abortReport = policyStateFailureReport(title, "failed", [{ title, chunk: lines[0] }]);
  assert.equal(abortReport.status, "failed");
  assert.ok(reporterOutput.includes(duringNavigation
    ? "first_link_start=activation first_link_failure=destination"
    : "first_link_start=unavailable first_link_failure=unavailable"),
  "start phase is immutable and unrelated pages never inherit the link action");
  assert.ok(reporterOutput.includes(hasStateTree ? "first_flight=unmarked_tree" : "first_flight=other_rsc"));
  assert.doesNotMatch(reporterOutput, /PRIVATE_TREE|candidate\.local\.test|_rsc=synthetic|ERR_ABORTED|candidate-policy-state-diagnostic-rejected-safe/u);
  tracker.requestFinished(request);
  if (scope) assert.equal(tracker.endOwnedAction(scope), true);
}

const cappedTournamentEvidence = healthyTournamentEvidence();
for (let index = 0; index < 513; index += 1) {
  tournamentListRscHelpers.record(cappedTournamentEvidence, makeTournamentListRscRequest(), false);
}
assert.equal(cappedTournamentEvidence.tournamentListRscFailureCount, 512);
assert.equal(cappedTournamentEvidence.tournamentListRscFailureEventCount, 512);
assert.equal(cappedTournamentEvidence.tournamentListRscFailuresTruncated, true);
assert.throws(() => tournamentListRscHelpers.assertHealthy(cappedTournamentEvidence),
  /Candidate tournament-list RSC request failed/u,
  "counter saturation fails closed");

async function lateRscArrivalDuringBrowserFlushContract() {
  const context = Object.freeze({ id: "late-rsc-context" });
  let browserFlushes = 0;
  let responseReads = 0;
  let lateRequest;
  let tools;
  const page = {
    context: () => context,
    evaluate: async (callback) => {
      const callbackSource = String(callback);
      assert.match(callbackSource, /requestAnimationFrame\(\(\) => requestAnimationFrame/u);
      browserFlushes += 1;
      if (browserFlushes <= 2) assert.match(callbackSource, /document\.readyState === "complete"/u);
      if (browserFlushes === 3) {
        inFlight.add(lateRequest);
        tools.start(evidence, page, lateRequest);
        tools.signal(evidence, page);
        setTimeout(() => tools.finish(evidence, lateRequest), 0);
      }
      return true;
    },
  };
  const inFlight = new Set();
  const evidence = {
    contextClosed: false,
    policyRequestFailureCount: 0,
    policyRequestFailuresTruncated: false,
    inFlightRequestsByPage: new Map([[page, inFlight]]),
    rscRequestLedgerOverflowByPage: new Set(),
    requestLedgerWaitersByPage: new Map(),
    activeRscDrainByPage: new WeakMap(),
    requestDiagnosticMetadata: new WeakMap(),
    responseHeadersByRequest: new WeakSet(),
  };
  lateRequest = {
    url: () => `${candidateOrigin}/patches/fixed?_rsc=synthetic`,
    method: () => "GET",
    resourceType: () => "fetch",
    headers: () => ({ rsc: "1" }),
    response: () => {
      responseReads += 1;
      return new Promise(() => undefined);
    },
    failure: () => null,
  };
  const ledgerStart = candidateAcceptanceSource.indexOf("function signalCandidateRequestLedgerChange(");
  const ledgerEnd = candidateAcceptanceSource.indexOf("\nfunction candidateRequestTargetRelation", ledgerStart);
  const requestStartHelperStart = candidateAcceptanceSource.indexOf("function recordCandidateRscDrainRequestStart(");
  const requestStartHelperEnd = candidateAcceptanceSource.indexOf("\nfunction finishCandidateRequestDiagnostic", requestStartHelperStart);
  const drainStart = candidateAcceptanceSource.indexOf("function isCandidateRouteRscFetch(");
  const drainEnd = candidateAcceptanceSource.indexOf("\nasync function assertPolicy", drainStart);
  assert.ok(ledgerStart >= 0 && ledgerEnd > ledgerStart
    && requestStartHelperStart >= 0 && requestStartHelperEnd > requestStartHelperStart
    && drainStart >= 0 && drainEnd > drainStart);
  const compiled = typescript.transpileModule([
    candidateAcceptanceSource.slice(ledgerStart, ledgerEnd),
    candidateAcceptanceSource.slice(requestStartHelperStart, requestStartHelperEnd),
    candidateAcceptanceSource.slice(drainStart, drainEnd),
  ].join("\n"), {
    compilerOptions: { target: typescript.ScriptTarget.ES2022 },
  }).outputText;
  const createDrain = new Function(
    "origin",
    "evidenceByContext",
    "candidateProjectNames",
    "candidatePublicPolicyStateJourneys",
    "setTimeout",
    "clearTimeout",
    "Date",
    "console",
    `${compiled}; return {
      drain: settleCandidatePendingRscFetchesBeforeNavigation,
      start: recordCandidateRscDrainRequestStart,
      finish: finishCandidateRequestDiagnostic,
      signal: signalCandidateRequestLedgerChange,
    };`,
  );
  tools = createDrain(
    candidateOrigin,
    new Map([[context, evidence]]),
    new Set(["desktop-chromium", "pixel-5-chromium", "iphone-13-webkit"]),
    new Set(["candidate:anonymous-public-routes", "candidate:public-content-rendering"]),
    setTimeout,
    clearTimeout,
    Date,
    { info: () => undefined },
  );
  evidence.requestDiagnosticMetadata.set(lateRequest, {
    requestPage: page,
    sameOriginRscFetch: true,
    prefetchHint: false,
  });

  const drainPromise = tools.drain(page, true, "public_content_detail_navigation");
  await drainPromise;

  assert.equal(browserFlushes, 5, "two readiness samples precede the strict drain and late arrivals are drained before two empty post-flush observations");
  assert.equal(responseReads, 0, "the ledger terminal event releases a request with an unresolved body promise");
  assert.equal(inFlight.size, 0, "the ledger is empty when navigation may begin");
  assert.equal(evidence.policyRequestFailureCount, 0, "the strict request failure counter is unchanged");
  assert.equal(evidence.activeRscDrainByPage.has(page), false, "the active drain observation is cleared");

  browserFlushes = 0;
  await tools.drain(page, false, "public_content_detail_navigation");
  assert.equal(browserFlushes, 2, "the strict drain always waits for readiness; the flag still controls post-drain layout flushing");
}

async function strictRscDrainEventContracts() {
  const context = Object.freeze({ id: "strict-rsc-context" });
  const page = {
    context: () => context,
    evaluate: async (callback) => {
      assert.match(String(callback), /requestAnimationFrame\(\(\) => requestAnimationFrame/u);
      assert.match(String(callback), /document\.readyState === "complete"/u);
      return true;
    },
  };
  const compileDrain = (evidence, options = {}) => {
    const ledgerStart = candidateAcceptanceSource.indexOf("function signalCandidateRequestLedgerChange(");
    const ledgerEnd = candidateAcceptanceSource.indexOf("\nfunction candidateRequestTargetRelation", ledgerStart);
    const requestStartHelperStart = candidateAcceptanceSource.indexOf("function recordCandidateRscDrainRequestStart(");
    const requestStartHelperEnd = candidateAcceptanceSource.indexOf("\nfunction finishCandidateRequestDiagnostic", requestStartHelperStart);
    const drainStart = candidateAcceptanceSource.indexOf("function isCandidateRouteRscFetch(");
    const drainEnd = candidateAcceptanceSource.indexOf("\nasync function assertPolicy", drainStart);
    const compiled = typescript.transpileModule([
      candidateAcceptanceSource.slice(ledgerStart, ledgerEnd),
      candidateAcceptanceSource.slice(requestStartHelperStart, requestStartHelperEnd),
      candidateAcceptanceSource.slice(drainStart, drainEnd),
    ].join("\n"), { compilerOptions: { target: typescript.ScriptTarget.ES2022 } }).outputText;
    const factory = new Function(
      "origin",
      "evidenceByContext",
      "candidateProjectNames",
      "candidatePublicPolicyStateJourneys",
      "setTimeout",
      "clearTimeout",
      "Date",
      "console",
      `${compiled}; return {
        drain: settleCandidatePendingRscFetchesBeforeNavigation,
        start: recordCandidateRscDrainRequestStart,
        finish: finishCandidateRequestDiagnostic,
        recordFailure: recordCandidateRscDrainRequestFailure,
        recordListFailure: recordCandidateTournamentListRscFailure,
        assertListHealthy: assertCandidateTournamentListRscHealthy,
        signal: signalCandidateRequestLedgerChange,
      };`,
    );
    return factory(
      candidateOrigin,
      new Map([[context, evidence]]),
      new Set(["desktop-chromium", "pixel-5-chromium", "iphone-13-webkit"]),
      new Set(["candidate:anonymous-public-routes", "candidate:public-content-rendering"]),
      options.setTimeout ?? setTimeout,
      options.clearTimeout ?? clearTimeout,
      options.Date ?? Date,
      options.console ?? { info: () => undefined },
    );
  };
  const makeEvidence = (inFlight) => ({
    ...healthyTournamentEvidence(),
    contextClosed: false,
    policyRequestFailuresTruncated: false,
    inFlightRequestsByPage: new Map([[page, inFlight]]),
    rscRequestLedgerOverflowByPage: new Set(),
    requestLedgerWaitersByPage: new Map(),
    responseHeadersByRequest: new WeakSet(),
    project: "iphone-13-webkit",
    engine: "webkit",
    journey: "candidate:anonymous-public-routes",
  });
  const request = {
    url: () => `${candidateOrigin}/tournaments?_rsc=synthetic`,
    method: () => "GET",
    resourceType: () => "fetch",
    headers: () => ({ rsc: "1", "next-router-prefetch": "1" }),
    response: () => new Promise(() => undefined),
  };
  const cappedEvidence = makeEvidence(new Set());
  const cappedObservation = {
    observedRequests: new Set(Array.from({ length: 512 }, (_unused, index) => ({ index }))),
    readinessFramesActive: true,
    rscRequestStartedDuringReadinessFrame: false,
  };
  cappedEvidence.activeRscDrainByPage.set(page, cappedObservation);
  cappedEvidence.requestDiagnosticMetadata.set(request, { sameOriginRscFetch: true });
  const cappedTools = compileDrain(cappedEvidence);
  cappedTools.start(cappedEvidence, page, request);
  assert.equal(cappedObservation.rscRequestStartedDuringReadinessFrame, true,
    "readiness start detection does not rely on growing the bounded observation set");
  assert.equal(cappedEvidence.rscRequestLedgerOverflowByPage.has(page), true,
    "a new RSC start beyond the bounded diagnostic set fails closed");
  const waitForSnapshotMember = async (evidence, requestToFind) => {
    for (let attempts = 0; attempts < 100; attempts += 1) {
      const observation = evidence.activeRscDrainByPage.get(page);
      if (observation?.pendingSnapshotRequests.has(requestToFind)) return observation;
      await new Promise((resolve) => setImmediate(resolve));
    }
    throw new Error("Synthetic RSC request did not reach the strict snapshot.");
  };

  const failedInFlight = new Set([request]);
  const failedEvidence = makeEvidence(failedInFlight);
  failedEvidence.requestDiagnosticMetadata.set(request, {
    requestPage: page,
    sameOriginRscFetch: true,
    prefetchHint: true,
  });
  const expectedCancellationTracker = createCandidateRequestCancellationTracker(candidateOrigin);
  assert.equal(expectedCancellationTracker.requestStarted(page, request, {
    url: `${candidateOrigin}/tournaments?_rsc=synthetic`,
    isNavigation: false,
    method: "GET",
    resourceType: "fetch",
    rscHeader: "1",
    prefetchTier: "1",
    hasSegmentPrefetch: true,
    hasStateTree: false,
  }), true);
  const failedDiagnostics = [];
  const failedTools = compileDrain(failedEvidence, {
    console: { info: (prefix, payload) => failedDiagnostics.push([prefix, JSON.parse(payload)]) },
  });
  const failedDrain = failedTools.drain(page, false, "tournament_list_navigation");
  const failedObservation = await waitForSnapshotMember(failedEvidence, request);
  assert.equal(failedObservation.readinessFramesActive, false,
    "the exact live request remains in flight after readiness and is captured by the strict batch");
  failedTools.recordFailure(failedEvidence, request);
  const capturedExpectedCancellation = expectedCancellationTracker.isExpectedCancellation(
    request,
    "chromium",
    "net::ERR_ABORTED",
  );
  assert.equal(capturedExpectedCancellation, true, "fixture models the existing exact eligible Next prefetch cancellation");
  failedTools.recordListFailure(failedEvidence, request, capturedExpectedCancellation);
  assert.equal(failedEvidence.tournamentListRscFailureCount, 1,
    "a classified cancellation stays fatal when the exact request belongs to the captured strict snapshot");
  assert.equal(failedEvidence.tournamentListRscCapturedDrainFailureCount, 1);
  assert.equal(failedEvidence.tournamentListRscExpectedCancellationCount, 0);
  failedTools.finish(failedEvidence, request);
  await assert.rejects(failedDrain, /Candidate route request failed before navigation/u);
  assert.equal(failedEvidence.policyRequestFailureCount, 0);
  assert.equal(failedInFlight.size, 0);
  assert.equal(failedDiagnostics.length, 1, "an immediate request failure emits one closed diagnostic");
  assert.equal(failedDiagnostics[0][0], "[candidate-rsc-drain-diagnostic] ");
  assert.deepEqual({
    abort_kind: failedDiagnostics[0][1].abort_kind,
    request_failure_count: failedDiagnostics[0][1].request_failure_count,
    policy_failure_count: failedDiagnostics[0][1].policy_failure_count,
    ledger_overflow: failedDiagnostics[0][1].ledger_overflow,
  }, {
    abort_kind: "request_failure",
    request_failure_count: 1,
    policy_failure_count: 0,
    ledger_overflow: false,
  });
  assert.doesNotMatch(JSON.stringify(failedDiagnostics), /candidate\.local\.test|_rsc=synthetic|net::ERR_ABORTED/u,
    "diagnostics never include request URLs or browser error text");

  const samePageHeldRequest = {
    url: () => `${candidateOrigin}/tournaments?_rsc=held`,
    method: () => "GET",
    resourceType: () => "fetch",
    headers: () => ({ rsc: "1" }),
  };
  const transientPrefetch = {
    url: () => `${candidateOrigin}/tournaments?_rsc=transient-prefetch`,
    method: () => "GET",
    resourceType: () => "fetch",
    headers: () => ({ rsc: "1", "next-router-prefetch": "1" }),
  };
  const samePageInFlight = new Set([samePageHeldRequest]);
  const samePageEvidence = makeEvidence(samePageInFlight);
  samePageEvidence.requestDiagnosticMetadata.set(samePageHeldRequest, {
    requestPage: page,
    sameOriginRscFetch: true,
    prefetchHint: false,
  });
  const samePageTracker = createCandidateRequestCancellationTracker(candidateOrigin);
  assert.equal(samePageTracker.requestStarted(page, transientPrefetch, {
    url: transientPrefetch.url(),
    isNavigation: false,
    method: "GET",
    resourceType: "fetch",
    rscHeader: "1",
    prefetchTier: "1",
    hasSegmentPrefetch: true,
    hasStateTree: false,
  }), true);
  const samePageTools = compileDrain(samePageEvidence);
  const defaultEvaluate = page.evaluate;
  let samePageReadinessSamples = 0;
  page.evaluate = async (callback) => {
    assert.match(String(callback), /document\.readyState === "complete"/u);
    samePageReadinessSamples += 1;
    if (samePageReadinessSamples === 2) {
      const observation = samePageEvidence.activeRscDrainByPage.get(page);
      assert.equal(observation?.readinessFramesActive, true);
      samePageInFlight.add(transientPrefetch);
      samePageEvidence.requestDiagnosticMetadata.set(transientPrefetch, {
        requestPage: page,
        sameOriginRscFetch: true,
        prefetchHint: true,
      });
      samePageTools.start(samePageEvidence, page, transientPrefetch);
      samePageTools.signal(samePageEvidence, page);
      samePageTools.recordFailure(samePageEvidence, transientPrefetch);
      const expectedTransientCancellation = samePageTracker.isExpectedCancellation(
        transientPrefetch,
        "chromium",
        "net::ERR_ABORTED",
      );
      assert.equal(expectedTransientCancellation, true);
      samePageTools.recordListFailure(samePageEvidence, transientPrefetch, expectedTransientCancellation);
      samePageTools.finish(samePageEvidence, transientPrefetch);
      samePageTracker.requestFinished(transientPrefetch);
    }
    return true;
  };
  const samePageDrain = samePageTools.drain(page, false, "tournament_list_navigation");
  const samePageSnapshot = await waitForSnapshotMember(samePageEvidence, samePageHeldRequest);
  assert.equal(samePageSnapshot.pendingSnapshotRequests.has(samePageHeldRequest), true,
    "readiness never requires a live ledger to become empty before strict capture");
  samePageTools.finish(samePageEvidence, samePageHeldRequest);
  await samePageDrain;
  assert.equal(samePageReadinessSamples, 4,
    "a same-frame RSC start resets the two-sample readiness window");
  page.evaluate = defaultEvaluate;
  assert.equal(samePageEvidence.policyRequestFailureCount, 0,
    "an exact same-page optional prefetch cancelled before the strict snapshot remains eligible");
  assert.doesNotThrow(() => samePageTools.assertListHealthy(samePageEvidence),
    "an exact pre-snapshot optional cancellation is counted as expected without failing the route counter");
  assert.equal(samePageEvidence.tournamentListRscExpectedCancellationCount, 1);
  assert.equal(samePageEvidence.tournamentListRscFailureCount, 0);

  const invalidCancelRequest = {
    url: () => `${candidateOrigin}/tournaments?_rsc=ordinary`,
    method: () => "GET",
    resourceType: () => "fetch",
    headers: () => ({ rsc: "1" }),
  };
  const invalidHeldRequest = {
    url: () => `${candidateOrigin}/tournaments?_rsc=invalid-held`,
    method: () => "GET",
    resourceType: () => "fetch",
    headers: () => ({ rsc: "1" }),
  };
  const invalidInFlight = new Set([invalidHeldRequest]);
  const invalidEvidence = makeEvidence(invalidInFlight);
  invalidEvidence.requestDiagnosticMetadata.set(invalidHeldRequest, {
    requestPage: page,
    sameOriginRscFetch: true,
    prefetchHint: false,
  });
  const invalidTracker = createCandidateRequestCancellationTracker(candidateOrigin);
  assert.equal(invalidTracker.requestStarted(page, invalidCancelRequest, {
    url: invalidCancelRequest.url(),
    isNavigation: false,
    method: "GET",
    resourceType: "fetch",
    rscHeader: "1",
    prefetchTier: null,
    hasSegmentPrefetch: false,
    hasStateTree: false,
  }), true);
  const invalidDiagnostics = [];
  const invalidTools = compileDrain(invalidEvidence, {
    console: { info: (prefix, payload) => invalidDiagnostics.push([prefix, JSON.parse(payload)]) },
  });
  let invalidReadinessSamples = 0;
  page.evaluate = async (callback) => {
    assert.match(String(callback), /document\.readyState === "complete"/u);
    invalidReadinessSamples += 1;
    if (invalidReadinessSamples === 1) {
      const observation = invalidEvidence.activeRscDrainByPage.get(page);
      assert.equal(observation?.readinessFramesActive, true);
      invalidInFlight.add(invalidCancelRequest);
      invalidEvidence.requestDiagnosticMetadata.set(invalidCancelRequest, {
        requestPage: page,
        sameOriginRscFetch: true,
        prefetchHint: false,
      });
      invalidTools.start(invalidEvidence, page, invalidCancelRequest);
      invalidTools.signal(invalidEvidence, page);
      invalidTools.recordFailure(invalidEvidence, invalidCancelRequest);
      const expectedInvalidCancellation = invalidTracker.isExpectedCancellation(
        invalidCancelRequest,
        "chromium",
        "net::ERR_ABORTED",
      );
      assert.equal(expectedInvalidCancellation, false,
        "an unmarked ordinary RSC request does not gain the optional-prefetch exception");
      invalidTools.recordListFailure(invalidEvidence, invalidCancelRequest, expectedInvalidCancellation);
      invalidEvidence.policyRequestFailureCount += 1;
      invalidTools.finish(invalidEvidence, invalidCancelRequest);
      invalidTracker.requestFinished(invalidCancelRequest);
      invalidTools.finish(invalidEvidence, invalidHeldRequest);
    }
    return true;
  };
  const invalidDrain = invalidTools.drain(page, false, "tournament_list_navigation");
  await assert.rejects(invalidDrain, /Candidate route request failed before navigation/u);
  assert.deepEqual({
    abort_kind: invalidDiagnostics[0]?.[1]?.abort_kind,
    phase: invalidDiagnostics[0]?.[1]?.phase,
    request_failure_count: invalidDiagnostics[0]?.[1]?.request_failure_count,
    policy_failure_count: invalidDiagnostics[0]?.[1]?.policy_failure_count,
  }, { abort_kind: "policy_failure", phase: "readiness_frames", request_failure_count: 0, policy_failure_count: 1 });
  page.evaluate = defaultEvaluate;

  const saturatedEvidence = makeEvidence(new Set());
  saturatedEvidence.policyRequestFailureCount = 255;
  saturatedEvidence.policyRequestFailuresTruncated = true;
  const saturatedDiagnostics = [];
  const saturatedTools = compileDrain(saturatedEvidence, {
    console: { info: (prefix, payload) => saturatedDiagnostics.push([prefix, JSON.parse(payload)]) },
  });
  await assert.rejects(
    saturatedTools.drain(page, false, "tournament_list_navigation"),
    /Candidate route request failed before navigation/u,
  );
  assert.deepEqual({
    abort_kind: saturatedDiagnostics[0]?.[1]?.abort_kind,
    policy_failure_count: saturatedDiagnostics[0]?.[1]?.policy_failure_count,
    policy_failures_truncated: saturatedDiagnostics[0]?.[1]?.policy_failures_truncated,
  }, { abort_kind: "policy_failure", policy_failure_count: 0, policy_failures_truncated: true });

  const otherPage = { context: () => context };
  const heldRequest = {
    url: () => `${candidateOrigin}/tournaments?_rsc=held`,
    method: () => "GET",
    resourceType: () => "fetch",
    headers: () => ({ rsc: "1" }),
  };
  const otherRequest = {
    url: () => `${candidateOrigin}/tournaments?_rsc=other-prefetch`,
    method: () => "GET",
    resourceType: () => "fetch",
    headers: () => ({ rsc: "1", "next-router-prefetch": "1" }),
  };
  const otherPageEvidence = makeEvidence(new Set([heldRequest]));
  otherPageEvidence.inFlightRequestsByPage.set(otherPage, new Set([otherRequest]));
  otherPageEvidence.requestDiagnosticMetadata.set(heldRequest, {
    requestPage: page,
    sameOriginRscFetch: true,
    prefetchHint: false,
  });
  otherPageEvidence.requestDiagnosticMetadata.set(otherRequest, {
    requestPage: otherPage,
    sameOriginRscFetch: true,
    prefetchHint: true,
  });
  const otherPageTracker = createCandidateRequestCancellationTracker(candidateOrigin);
  assert.equal(otherPageTracker.requestStarted(otherPage, otherRequest, {
    url: otherRequest.url(),
    isNavigation: false,
    method: "GET",
    resourceType: "fetch",
    rscHeader: "1",
    prefetchTier: "1",
    hasSegmentPrefetch: true,
    hasStateTree: false,
  }), true);
  const otherPageTools = compileDrain(otherPageEvidence);
  const otherPageDrain = otherPageTools.drain(page, false, "tournament_list_navigation");
  await waitForSnapshotMember(otherPageEvidence, heldRequest);
  const otherPageExpectedCancellation = otherPageTracker.isExpectedCancellation(
    otherRequest,
    "chromium",
    "net::ERR_ABORTED",
  );
  assert.equal(otherPageExpectedCancellation, true);
  otherPageTools.recordListFailure(otherPageEvidence, otherRequest, otherPageExpectedCancellation);
  otherPageTools.recordFailure(otherPageEvidence, otherRequest);
  otherPageTools.finish(otherPageEvidence, otherRequest);
  otherPageTracker.requestFinished(otherRequest);
  otherPageTools.finish(otherPageEvidence, heldRequest);
  await otherPageDrain;
  assert.equal(otherPageEvidence.policyRequestFailureCount, 0,
    "an exact optional prefetch cancellation on another page does not poison this page's drain");
  assert.equal(otherPageEvidence.activeRscDrainByPage.has(page), false);

  const overflowEvidence = makeEvidence(new Set());
  overflowEvidence.rscRequestLedgerOverflowByPage.add(page);
  const overflowTools = compileDrain(overflowEvidence);
  await assert.rejects(
    overflowTools.drain(page, false, "tournament_list_navigation"),
    /Candidate route request failed before navigation/u,
  );

  let fakeNow = 0;
  const fakeTimers = new Set();
  const fakeTimeout = (callback, delay) => {
    const timerId = setImmediate(() => {
      fakeTimers.delete(timerId);
      fakeNow = Math.max(fakeNow, delay);
      callback();
    });
    fakeTimers.add(timerId);
    return timerId;
  };
  const fakeClearTimeout = (timerId) => {
    fakeTimers.delete(timerId);
    clearImmediate(timerId);
  };
  const readinessTimeoutEvidence = makeEvidence(new Set());
  const readinessTimeoutDiagnostics = [];
  const evaluateBeforeReadinessTimeout = page.evaluate;
  page.evaluate = async () => new Promise(() => undefined);
  const readinessTimeoutTools = compileDrain(readinessTimeoutEvidence, {
    setTimeout: fakeTimeout,
    clearTimeout: fakeClearTimeout,
    Date: { now: () => fakeNow },
    console: { info: (prefix, payload) => readinessTimeoutDiagnostics.push([prefix, JSON.parse(payload)]) },
  });
  fakeNow = 0;
  await assert.rejects(
    readinessTimeoutTools.drain(page, false, "tournament_list_navigation"),
    /Candidate route RSC request did not settle before navigation/u,
  );
  assert.equal(fakeNow, 10_000, "readiness consumes the same absolute ten-second drain deadline");
  assert.equal(readinessTimeoutDiagnostics[0]?.[1]?.phase, "readiness_frames");
  assert.equal(readinessTimeoutEvidence.activeRscDrainByPage.has(page), false);
  page.evaluate = evaluateBeforeReadinessTimeout;

  const hangingInFlight = new Set([request]);
  const hangingEvidence = makeEvidence(hangingInFlight);
  hangingEvidence.requestDiagnosticMetadata.set(request, {
    requestPage: page,
    sameOriginRscFetch: true,
    prefetchHint: true,
  });
  hangingEvidence.responseHeadersByRequest.add(request);
  const timeoutPayloads = [];
  const hangingTools = compileDrain(hangingEvidence, {
    setTimeout: fakeTimeout,
    clearTimeout: fakeClearTimeout,
    Date: { now: () => fakeNow },
    console: { info: (prefix, payload) => timeoutPayloads.push([prefix, JSON.parse(payload)]) },
  });
  await assert.rejects(
    hangingTools.drain(page, false, "tournament_list_navigation"),
    /Candidate route RSC request did not settle before navigation/u,
  );
  assert.equal(fakeNow, 10_000, "an actually hanging stream remains under the unchanged ten-second absolute bound");
  assert.equal(hangingEvidence.activeRscDrainByPage.has(page), false, "timeout cleanup releases active observation state");
  assert.equal(timeoutPayloads.length, 1);
  assert.equal(timeoutPayloads[0][0], "[candidate-rsc-drain-diagnostic] ");
  assert.deepEqual({
    phase: timeoutPayloads[0][1].phase,
    timeout_ms: timeoutPayloads[0][1].timeout_ms,
    current_pending_count: timeoutPayloads[0][1].current_pending_count,
    response_headers_received_count: timeoutPayloads[0][1].response_headers_received_count,
    body_pending_count: timeoutPayloads[0][1].body_pending_count,
    prefetch_hint_count: timeoutPayloads[0][1].prefetch_hint_count,
  }, {
    phase: "request_ledger",
    timeout_ms: 10_000,
    current_pending_count: 1,
    response_headers_received_count: 1,
    body_pending_count: 1,
    prefetch_hint_count: 1,
  });

  const missedSignalInFlight = new Set([request]);
  const missedSignalEvidence = makeEvidence(missedSignalInFlight);
  missedSignalEvidence.requestDiagnosticMetadata.set(request, {
    requestPage: page,
    sameOriginRscFetch: true,
    prefetchHint: false,
  });
  let missedSignalTimerCalls = 0;
  const missedSignalTools = compileDrain(missedSignalEvidence, {
    setTimeout: (callback, delay) => {
      missedSignalTimerCalls += 1;
      if (missedSignalTimerCalls === 3) missedSignalInFlight.clear();
      return fakeTimeout(callback, delay);
    },
    clearTimeout: fakeClearTimeout,
    Date: { now: () => fakeNow },
  });
  fakeNow = 0;
  await missedSignalTools.drain(page, false, "tournament_list_navigation");
  assert.equal(missedSignalTimerCalls, 3,
    "two readiness frame guards share the third timer with the exact ledger wait");
  assert.equal(missedSignalEvidence.activeRscDrainByPage.has(page), false,
    "the post-subscription ledger recheck observes completion even when its notification was missed");

  const closedInFlight = new Set([request]);
  const closedEvidence = makeEvidence(closedInFlight);
  closedEvidence.requestDiagnosticMetadata.set(request, {
    requestPage: page,
    sameOriginRscFetch: true,
    prefetchHint: false,
  });
  let closedTimerCalls = 0;
  const closedTools = compileDrain(closedEvidence, {
    setTimeout: (callback, delay) => {
      closedTimerCalls += 1;
      if (closedTimerCalls === 3) {
        closedEvidence.contextClosed = true;
        closedInFlight.clear();
        closedEvidence.requestLedgerWaitersByPage.clear();
      }
      return fakeTimeout(callback, delay);
    },
    clearTimeout: fakeClearTimeout,
    Date: { now: () => fakeNow },
  });
  fakeNow = 0;
  await assert.rejects(
    closedTools.drain(page, false, "tournament_list_navigation"),
    /Candidate browser context closed during RSC drain/u,
  );
  assert.equal(closedTimerCalls, 3,
    "context close is exercised against an already captured strict snapshot");
  assert.equal(closedEvidence.activeRscDrainByPage.has(page), false,
    "lost context cannot look like successful empty-ledger completion");
}

const cancellationTracker = createCandidateRequestCancellationTracker(candidateOrigin);
assert.equal(cancellationTracker.isRecognizedCancellation("chromium", "net::ERR_ABORTED"), true);
assert.equal(cancellationTracker.isRecognizedCancellation("chromium", "ERR_ABORTED"), false);
assert.equal(cancellationTracker.isRecognizedCancellation("chromium", "net::ERR_ABORTED extra"), false);
assert.equal(cancellationTracker.isRecognizedCancellation("webkit", "Request cancelled by navigation"), true);
assert.equal(cancellationTracker.isRecognizedCancellation("webkit", "Request canceled by navigation"), false);
assert.equal(cancellationTracker.isRecognizedCancellation("webkit", "Request Cancelled by navigation"), false);
assert.equal(cancellationTracker.isRecognizedCancellation("webkit", "net::ERR_ABORTED"), false);
assert.equal(cancellationTracker.isRecognizedCancellation("unknown", "net::ERR_ABORTED"), false);
assert.equal(cancellationTracker.isRecognizedCancellation("webkit", null), false);

const pageInContextOne = Object.freeze({ context: 1, page: 1 });
const pageInContextTwo = Object.freeze({ context: 2, page: 1 });
const inflightForNavigation = Object.freeze({ request: "pre-navigation" });
const inflightForClose = Object.freeze({ request: "pre-close" });
const completedBeforeAction = Object.freeze({ request: "already-completed" });
assert.equal(cancellationTracker.requestStarted(pageInContextOne, inflightForNavigation, {
  url: `${candidateOrigin}/api/v1/content/patch-index?private-token=not-printed`,
  isNavigation: false,
}), true);
assert.equal(cancellationTracker.failureOwnership(inflightForNavigation), "outside_action");
assert.equal(cancellationTracker.requestStarted(pageInContextTwo, inflightForClose, {
  url: `${candidateOrigin}/_next/static/private-bundle.js`,
  isNavigation: false,
}), true);
assert.equal(cancellationTracker.requestStarted(pageInContextOne, completedBeforeAction, {
  url: `${candidateOrigin}/api/v1/profile/me`,
  isNavigation: false,
}), true);
assert.equal(cancellationTracker.requestFinished(completedBeforeAction), true);
assert.equal(cancellationTracker.requestFinished(completedBeforeAction), false);
assert.equal(cancellationTracker.requestStarted("untagged-page", Object.freeze({}), {
  url: `${candidateOrigin}/api/v1/content/patch-index`,
  isNavigation: false,
}), false);
assert.equal(cancellationTracker.requestStarted(pageInContextOne, "untagged-request", {
  url: `${candidateOrigin}/api/v1/content/patch-index`,
  isNavigation: false,
}), false);
const mainFrameRequest = Object.freeze({ request: "main-frame" });
assert.equal(cancellationTracker.requestStarted(pageInContextOne, mainFrameRequest, {
  url: `${candidateOrigin}/profile/me`,
  isNavigation: true,
}), true);
assert.equal(cancellationTracker.failureOwnership(mainFrameRequest), "navigation");
const unknownNavigationKind = Object.freeze({ request: "unknown-navigation-kind" });
assert.equal(cancellationTracker.requestStarted(pageInContextOne, unknownNavigationKind, {
  url: `${candidateOrigin}/api/v1/content/patch-index`,
}), false);
const crossOriginRequest = Object.freeze({ request: "external" });
assert.equal(cancellationTracker.requestStarted(pageInContextOne, crossOriginRequest, {
  url: "https://external.invalid/private-image.png",
  isNavigation: false,
}), false);
assert.equal(cancellationTracker.failureOwnership(crossOriginRequest), "untracked");
const malformedUrlRequest = Object.freeze({ request: "malformed-url" });
assert.equal(cancellationTracker.requestStarted(pageInContextOne, malformedUrlRequest, {
  url: "not a URL",
  isNavigation: false,
}), false);

const navigationScope = cancellationTracker.beginOwnedAction(pageInContextOne, "navigation");
assert.ok(navigationScope && Object.isFrozen(navigationScope));
assert.deepEqual(Object.keys(navigationScope), []);
assert.equal(cancellationTracker.failureOwnership(inflightForNavigation), "captured_active");
assert.equal(cancellationTracker.failureOwnership(mainFrameRequest), "navigation");
assert.equal(cancellationTracker.isExpectedCancellation(inflightForNavigation, "webkit", "net::ERR_ABORTED"), false);
assert.equal(cancellationTracker.isExpectedCancellation(inflightForNavigation, "chromium", "canceled"), false);
assert.equal(cancellationTracker.isExpectedCancellation(inflightForNavigation, "chromium", "some unknown failure"), false);
assert.equal(cancellationTracker.isExpectedCancellation(inflightForNavigation, "chromium", "net::ERR_ABORTED"), true);
assert.equal(cancellationTracker.isExpectedCancellation(inflightForNavigation, "chromium", "net::ERR_ABORTED"), false);
const newDuringNavigation = Object.freeze({ request: "started-after-navigation" });
assert.equal(cancellationTracker.requestStarted(pageInContextOne, newDuringNavigation, {
  url: `${candidateOrigin}/api/v1/content/patches/new`,
  isNavigation: false,
}), true);
assert.equal(cancellationTracker.failureOwnership(newDuringNavigation), "started_during_navigation");
assert.equal(cancellationTracker.isExpectedCancellation(newDuringNavigation, "chromium", "net::ERR_ABORTED"), false);
assert.equal(cancellationTracker.isExpectedCancellation(inflightForClose, "webkit", "Request cancelled"), false);

const closeScope = cancellationTracker.beginOwnedAction(pageInContextTwo, "page_close");
assert.ok(closeScope && Object.isFrozen(closeScope));
assert.equal(cancellationTracker.failureOwnership(inflightForClose), "captured_active");
assert.equal(cancellationTracker.isExpectedCancellation(inflightForClose, "webkit", "net::ERR_ABORTED"), false);
assert.equal(cancellationTracker.isExpectedCancellation(inflightForClose, "webkit", "Request canceled"), false);
const newDuringClose = Object.freeze({ request: "started-during-page-close" });
assert.equal(cancellationTracker.requestStarted(pageInContextTwo, newDuringClose, {
  url: `${candidateOrigin}/api/v1/content/patches/new`,
  isNavigation: false,
}), true);
assert.equal(cancellationTracker.failureOwnership(newDuringClose), "started_during_page_close");
assert.equal(cancellationTracker.isExpectedCancellation(newDuringClose, "webkit", "Request cancelled"), false);
assert.equal(cancellationTracker.isExpectedCancellation(inflightForClose, "webkit", "Request cancelled"), true);
assert.equal(cancellationTracker.isExpectedCancellation(inflightForClose, "webkit", "Request cancelled"), false);
assert.equal(cancellationTracker.requestFinished(inflightForNavigation), true);
assert.equal(cancellationTracker.requestFinished(inflightForClose), true);
assert.equal(cancellationTracker.endOwnedAction(navigationScope), true);
assert.equal(cancellationTracker.endOwnedAction(closeScope), true);
assert.equal(cancellationTracker.endOwnedAction(navigationScope), false);
assert.equal(cancellationTracker.requestFinished(mainFrameRequest), true);
assert.equal(cancellationTracker.requestFinished(newDuringClose), true);
assert.equal(cancellationTracker.isExpectedCancellation(newDuringNavigation, "chromium", "net::ERR_ABORTED"), false);
assert.equal(cancellationTracker.requestFinished(newDuringNavigation), true);

const expiredRequest = Object.freeze({ request: "scope-expiry" });
assert.equal(cancellationTracker.requestStarted(pageInContextOne, expiredRequest, {
  url: `${candidateOrigin}/api/v1/content/patch-index`,
  isNavigation: false,
}), true);
const expiredScope = cancellationTracker.beginOwnedAction(pageInContextOne, "page_close");
assert.equal(cancellationTracker.endOwnedAction(expiredScope), true);
assert.equal(cancellationTracker.failureOwnership(expiredRequest), "captured_closed");
const freshRequest = Object.freeze({ request: "fresh-scope" });
assert.equal(cancellationTracker.requestStarted(pageInContextOne, freshRequest, {
  url: `${candidateOrigin}/api/v1/profile/me`,
  isNavigation: false,
}), true);
assert.equal(cancellationTracker.failureOwnership(freshRequest), "outside_action");
const freshScope = cancellationTracker.beginOwnedAction(pageInContextOne, "navigation");
assert.equal(cancellationTracker.endOwnedAction(expiredScope), false);
assert.equal(cancellationTracker.failureOwnership(expiredRequest), "captured_closed");
assert.equal(cancellationTracker.failureOwnership(freshRequest), "captured_active");
assert.equal(cancellationTracker.isExpectedCancellation(expiredRequest, "chromium", "net::ERR_ABORTED"), true);
assert.equal(cancellationTracker.isExpectedCancellation(expiredRequest, "chromium", "net::ERR_ABORTED"), false);
assert.equal(cancellationTracker.requestFinished(expiredRequest), true);
assert.equal(cancellationTracker.isExpectedCancellation(freshRequest, "chromium", "net::ERR_ABORTED"), true);
assert.equal(cancellationTracker.endOwnedAction(freshScope), true);
assert.equal(cancellationTracker.requestFinished(freshRequest), true);
assert.equal(cancellationTracker.failureOwnership(freshRequest), "untracked");

const overlapRequest = Object.freeze({ request: "overlap-boundary" });
assert.equal(cancellationTracker.requestStarted(pageInContextOne, overlapRequest, {
  url: `${candidateOrigin}/api/v1/content/patch-index`,
  isNavigation: false,
}), true);
const activeOverlapScope = cancellationTracker.beginOwnedAction(pageInContextOne, "navigation");
assert.throws(
  () => cancellationTracker.beginOwnedAction(pageInContextOne, "page_close"),
  (error) => error instanceof Error
    && error.message === "Candidate request cancellation scope is already active.",
);
assert.equal(cancellationTracker.isExpectedCancellation(overlapRequest, "chromium", "net::ERR_ABORTED"), true);
assert.equal(cancellationTracker.endOwnedAction(activeOverlapScope), true);
assert.equal(cancellationTracker.beginOwnedAction(pageInContextOne, "preview_close"), null);
assert.equal(cancellationTracker.endOwnedAction(Object.freeze({})), false);
assert.equal(cancellationTracker.requestFinished(overlapRequest), true);

const teardownTracker = createCandidateRequestCancellationTracker(candidateOrigin);
const teardownPage = Object.freeze({ context: "teardown", page: 1 });
const pendingAtTeardown = Object.freeze({ request: "pending-at-teardown" });
assert.equal(teardownTracker.requestStarted(teardownPage, pendingAtTeardown, {
  url: `${candidateOrigin}/api/v1/content/patch-index`,
  isNavigation: false,
}), true);
const teardownScope = teardownTracker.beginOwnedAction(teardownPage, "page_close");
assert.equal(teardownTracker.failureOwnership(pendingAtTeardown), "captured_active");
teardownTracker.clearContext();
assert.equal(teardownTracker.failureOwnership(pendingAtTeardown), "untracked");
assert.equal(teardownTracker.isExpectedCancellation(pendingAtTeardown, "webkit", "Request cancelled"), false);
assert.equal(teardownTracker.endOwnedAction(teardownScope), false);
assert.equal(teardownTracker.requestFinished(pendingAtTeardown), false);
assert.equal(teardownTracker.requestStarted(teardownPage, Object.freeze({ request: "post-teardown" }), {
  url: `${candidateOrigin}/api/v1/content/patch-index`,
  isNavigation: false,
}), false);
assert.equal(teardownTracker.beginOwnedAction(teardownPage, "navigation"), null);

const nextPrefetchDetails = (overrides = {}) => ({
  url: `${candidateOrigin}/game/example?token=PRIVATE_NEXT_PREFETCH_TOKEN`,
  isNavigation: false,
  method: "GET",
  resourceType: "fetch",
  rscHeader: "1",
  prefetchTier: "1",
  hasSegmentPrefetch: true,
  hasStateTree: false,
  ...overrides,
});
let nextPrefetchTrackerOutput = "";
const savedNextPrefetchStdoutWrite = process.stdout.write;
process.stdout.write = (chunk) => {
  nextPrefetchTrackerOutput += Buffer.isBuffer(chunk) ? chunk.toString("utf8") : String(chunk);
  return true;
};
try {
  const eligiblePrefetches = [
    { prefetchTier: "1", hasSegmentPrefetch: true, hasStateTree: false, engine: "chromium", errorText: "net::ERR_ABORTED" },
    { prefetchTier: "1", hasSegmentPrefetch: false, hasStateTree: true, engine: "webkit", errorText: "Request cancelled by Next navigation" },
    { prefetchTier: "2", hasSegmentPrefetch: false, hasStateTree: true, engine: "chromium", errorText: "net::ERR_ABORTED" },
    { prefetchTier: "3", hasSegmentPrefetch: false, hasStateTree: true, engine: "webkit", errorText: "Request cancelled" },
    { url: `${candidateOrigin}/api/v10/prefetch`, prefetchTier: "1", hasSegmentPrefetch: true, hasStateTree: false, engine: "chromium", errorText: "net::ERR_ABORTED" },
    { url: `${candidateOrigin}/_nextish/prefetch`, prefetchTier: "1", hasSegmentPrefetch: true, hasStateTree: false, engine: "webkit", errorText: "Request cancelled" },
    { url: `${candidateOrigin}/assetsx/prefetch`, prefetchTier: "1", hasSegmentPrefetch: true, hasStateTree: false, engine: "chromium", errorText: "net::ERR_ABORTED" },
  ];
  for (const [index, overrides] of eligiblePrefetches.entries()) {
    const tracker = createCandidateRequestCancellationTracker(candidateOrigin);
    const page = Object.freeze({ kind: "eligible-next-prefetch", index });
    const request = Object.freeze({ kind: "eligible-next-prefetch", index });
    assert.equal(tracker.requestStarted(page, request, nextPrefetchDetails(overrides)), true);
    assert.equal(tracker.failureOwnership(request), "outside_action");
    assert.equal(tracker.isExpectedCancellation(request, overrides.engine, overrides.errorText), true);
    assert.equal(tracker.isExpectedCancellation(request, overrides.engine, overrides.errorText), false);
    assert.equal(tracker.requestFinished(request), true);
    assert.equal(tracker.failureOwnership(request), "untracked");
  }

  const ordinaryRscTracker = createCandidateRequestCancellationTracker(candidateOrigin);
  const ordinaryRscPage = Object.freeze({ kind: "ordinary-rsc-navigation-page" });
  const ordinaryRscRequest = Object.freeze({ kind: "ordinary-rsc-started-during-navigation" });
  const ordinaryRscNavigationScope = ordinaryRscTracker.beginOwnedAction(ordinaryRscPage, "navigation");
  assert.ok(ordinaryRscNavigationScope);
  // This same-origin request targets the successful click destination but lacks
  // the strict Next prefetch headers/tier required for the existing exception.
  assert.equal(ordinaryRscTracker.requestStarted(ordinaryRscPage, ordinaryRscRequest, nextPrefetchDetails({
    url: `${candidateOrigin}/game/example`,
    rscHeader: "1",
    prefetchTier: null,
    hasSegmentPrefetch: false,
    hasStateTree: false,
  })), true);
  assert.equal(ordinaryRscTracker.failureOwnership(ordinaryRscRequest), "started_during_navigation");
  assert.equal(ordinaryRscTracker.endOwnedAction(ordinaryRscNavigationScope), true);
  assert.equal(ordinaryRscTracker.isExpectedCancellation(ordinaryRscRequest, "chromium", "net::ERR_ABORTED"), false);
  assert.equal(ordinaryRscTracker.requestFinished(ordinaryRscRequest), true);

  const nearMisses = [
    { url: `${candidateOrigin}/api/v1`, reason: "api root" },
    { url: `${candidateOrigin}/api/v1/content/patch-index`, reason: "api child" },
    { url: `${candidateOrigin}/_next`, reason: "next root" },
    { url: `${candidateOrigin}/_next/static/chunk.js`, reason: "next child" },
    { url: `${candidateOrigin}/assets`, reason: "assets root" },
    { url: `${candidateOrigin}/assets/hero.png`, reason: "assets child" },
    { url: "https://external.invalid/game/example", reason: "cross origin" },
    { url: "not a URL", reason: "malformed URL" },
    { method: "POST", reason: "method" },
    { resourceType: "xhr", reason: "resource type" },
    { isNavigation: true, reason: "navigation" },
    { rscHeader: "true", reason: "RSC header" },
    { rscHeader: "1 ", reason: "RSC whitespace" },
    {
      rscHeader: "1",
      prefetchTier: null,
      hasStateTree: true,
      hasSegmentPrefetch: false,
      reason: "unmarked ordinary Next RSC",
    },
    { prefetchTier: "0", reason: "unsupported tier" },
    { prefetchTier: "4", reason: "unsupported tier" },
    { prefetchTier: 1, reason: "non-string tier" },
    { prefetchTier: "1", hasSegmentPrefetch: false, hasStateTree: false, reason: "empty tier one shape" },
    { prefetchTier: "2", hasSegmentPrefetch: true, hasStateTree: false, reason: "tier two requires state tree" },
    { prefetchTier: "3", hasSegmentPrefetch: true, hasStateTree: false, reason: "tier three requires state tree" },
    { hasSegmentPrefetch: "present", reason: "non-boolean segment shape" },
    { hasStateTree: "present", reason: "non-boolean state shape" },
  ];
  for (const [index, { reason, ...overrides }] of nearMisses.entries()) {
    const tracker = createCandidateRequestCancellationTracker(candidateOrigin);
    const page = Object.freeze({ kind: "near-miss-next-prefetch", index });
    const request = Object.freeze({ kind: "near-miss-next-prefetch", index });
    const started = tracker.requestStarted(page, request, nextPrefetchDetails(overrides));
    assert.equal(tracker.isExpectedCancellation(request, "chromium", "net::ERR_ABORTED"), false, reason);
    if (started) {
      assert.equal(tracker.failureOwnership(request), overrides.isNavigation ? "navigation" : "outside_action", reason);
      assert.equal(tracker.requestFinished(request), true, reason);
    } else {
      assert.equal(tracker.failureOwnership(request), "untracked", reason);
      assert.equal(tracker.requestFinished(request), false, reason);
    }
  }

  for (const errorText of ["net::ERR_CERT_AUTHORITY_INVALID", "some unknown failure", "ERR_ABORTED", "Request canceled"]) {
    const tracker = createCandidateRequestCancellationTracker(candidateOrigin);
    const page = Object.freeze({ errorText });
    const request = Object.freeze({ errorText });
    assert.equal(tracker.requestStarted(page, request, nextPrefetchDetails()), true);
    assert.equal(tracker.isExpectedCancellation(request, "chromium", errorText), false);
    assert.equal(tracker.failureOwnership(request), "outside_action");
    assert.equal(tracker.requestFinished(request), true);
    assert.equal(tracker.isExpectedCancellation(request, "chromium", "net::ERR_ABORTED"), false);
  }

  const clearPrefetchTracker = createCandidateRequestCancellationTracker(candidateOrigin);
  const clearPage = Object.freeze({ kind: "next-prefetch-clear" });
  const clearRequest = Object.freeze({ kind: "next-prefetch-clear" });
  assert.equal(clearPrefetchTracker.requestStarted(clearPage, clearRequest, nextPrefetchDetails()), true);
  clearPrefetchTracker.clearContext();
  assert.equal(clearPrefetchTracker.failureOwnership(clearRequest), "untracked");
  assert.equal(clearPrefetchTracker.isExpectedCancellation(clearRequest, "webkit", "Request cancelled"), false);
  assert.equal(clearPrefetchTracker.requestFinished(clearRequest), false);
} finally {
  process.stdout.write = savedNextPrefetchStdoutWrite;
}
assert.equal(nextPrefetchTrackerOutput, "");
assert.doesNotMatch(nextPrefetchTrackerOutput, /PRIVATE_NEXT_PREFETCH_TOKEN|candidate\.local\.test|next-router|state-tree/u);

async function candidateContextRscDrainHelperContract() {
  const helperStart = candidateAcceptanceSource.indexOf("async function settleCandidateContextRscFetchesBeforeNavigation(");
  const helperEnd = candidateAcceptanceSource.indexOf("\nfunction emitCandidateRscDrainDiagnostic", helperStart);
  assert.ok(helperStart >= 0 && helperEnd > helperStart);
  const compiled = typescript.transpileModule(candidateAcceptanceSource.slice(helperStart, helperEnd), {
    compilerOptions: { target: typescript.ScriptTarget.ES2022 },
  }).outputText;
  const calls = [];
  const activePage = (id, closed) => ({
    id,
    isClosed: () => closed,
  });
  const pages = [activePage("foreground", false), activePage("closed", true), activePage("background", false)];
  const settlePage = async (page, stableFrames, checkpoint) => {
    calls.push({ page: page.id, stableFrames, checkpoint });
  };
  const settleContext = new Function(
    "settleCandidatePendingRscFetchesBeforeNavigation",
    `${compiled}; return settleCandidateContextRscFetchesBeforeNavigation;`,
  )(settlePage);
  await settleContext({ pages: () => pages }, "tournament_list_navigation");
  assert.deepEqual(calls, [
    { page: "foreground", stableFrames: true, checkpoint: "tournament_list_navigation" },
    { page: "background", stableFrames: true, checkpoint: "tournament_list_navigation" },
  ], "the context drain awaits each open page and skips only pages already closed");
}

async function lifecycleCleanupHelperContract() {
  const phaseCalls = [];
  const allPhaseContexts = Array.from({ length: 14 }, (_, index) => ({
    id: `all-phases-${index}`,
    close: async () => {
      phaseCalls.push(`close:all-phases-${index}`);
      throw new Error("private close detail");
    },
  }));
  let allPhaseCallbackCounts = null;
  const allPhaseCounts = await settleCandidateLifecycle(
    allPhaseContexts,
    async (context) => {
      phaseCalls.push(`logout:${context.id}`);
      throw new Error("private logout detail");
    },
    async (context) => {
      phaseCalls.push(`policy:${context.id}`);
      throw new Error("private policy detail");
    },
    true,
    (counts) => { allPhaseCallbackCounts = counts; },
  );
  assert.deepEqual(allPhaseCounts, {
    logout_failure_count: 14,
    policy_failure_count: 14,
    close_failure_count: 14,
  });
  assert.deepEqual(allPhaseCallbackCounts, allPhaseCounts);
  assert.equal(phaseCalls.length, 42);
  for (const context of allPhaseContexts) {
    assert.ok(phaseCalls.includes(`logout:${context.id}`));
    assert.ok(phaseCalls.includes(`policy:${context.id}`));
    assert.ok(phaseCalls.includes(`close:${context.id}`));
  }

  const cleanupOnlyCalls = [];
  let cleanupOnlyCallbackCounts = null;
  let cleanupOnlyError = null;
  try {
    await settleCandidateLifecycle(
      [{ close: async () => { cleanupOnlyCalls.push("close"); } }],
      async () => { cleanupOnlyCalls.push("logout"); throw new Error("private logout detail"); },
      async () => { cleanupOnlyCalls.push("policy"); },
      false,
      (counts) => {
        cleanupOnlyCalls.push("callback");
        cleanupOnlyCallbackCounts = counts;
      },
    );
  } catch (error) {
    cleanupOnlyError = error;
  }
  assert.deepEqual(cleanupOnlyCalls, ["logout", "policy", "close", "callback"]);
  assert.deepEqual(cleanupOnlyCallbackCounts, {
    logout_failure_count: 1,
    policy_failure_count: 0,
    close_failure_count: 0,
  });
  assert.ok(cleanupOnlyError instanceof Error);
  assert.equal(cleanupOnlyError.message, "Candidate user workflow cleanup failed.");

  const originalError = new Error("primary workflow failure marker");
  let secondaryCounts = null;
  let caughtError = null;
  try {
    try {
      throw originalError;
    } finally {
      await settleCandidateLifecycle(
        [{ close: async () => { throw new Error("private close detail"); } }],
        async () => { throw new Error("private logout detail"); },
        async () => {},
        true,
        (counts) => { secondaryCounts = counts; },
      );
    }
  } catch (error) {
    caughtError = error;
  }
  assert.strictEqual(caughtError, originalError);
  assert.deepEqual(secondaryCounts, {
    logout_failure_count: 1,
    policy_failure_count: 0,
    close_failure_count: 1,
  });
}

const inviteReadinessSteps = [
  homeHydrationCheck.replace("page.locator", "playerPage.locator"),
  'await expect.poll(() => playerPage.evaluate(() => document.visibilityState)).toBe("visible");',
  'await expect(playerPage.getByTestId("tournament-search-filter")).toBeEnabled();',
  'const inviteInput = playerPage.getByLabel("Код приглашения");',
  "await expect(inviteInput).toBeVisible();",
  "await expect(inviteInput).toBeEditable();",
  "await inviteInput.focus();",
  "await expect(inviteInput).toBeFocused();",
  'await settleCandidatePendingRscFetchesBeforeNavigation(playerPage, true, "tournament_list_navigation");',
];
function hasCandidateInviteReadiness(source) {
  const parsed = typescript.createSourceFile(candidateSourceFile, source, typescript.ScriptTarget.Latest, true);
  const workflow = parsed.statements.find((step) => typescript.isExpressionStatement(step)
    && typescript.isCallExpression(step.expression)
    && step.expression.expression.getText(parsed) === "test"
    && step.expression.arguments[0]?.text === "candidate:user-workflow");
  const steps = workflow?.expression.arguments[1].body.statements.find(typescript.isTryStatement)
    ?.tryBlock.statements.map((step) => step.getText(parsed)) ?? [];
  const list = steps.indexOf('await withCandidatePageDeparture(playerPage, "navigation", () => playerPage.goto("/tournaments"), "registration_ui");');
  const waiter = steps.findIndex((step) => step.startsWith("const inviteFlightWaiter = candidateInviteFlight.waitForCandidateInviteFlight("));
  return list >= 0 && waiter > list + inviteReadinessSteps.length
    && inviteReadinessSteps.every((step, index) => steps[list + 1 + index] === step);
}
assert.ok(hasCandidateInviteReadiness(candidateAcceptanceSource));
for (const step of inviteReadinessSteps) {
  assert.ok(!hasCandidateInviteReadiness(candidateAcceptanceSource.replace(step, `if (false) { ${step} }`)));
}

async function candidateInviteFlightWaiterContract() {
  const page = new EventEmitter();
  const frame = {};
  page.mainFrame = () => frame;
  const expected = {
    origin: "https://candidate.example",
    pathname: "/tournaments/fixture-slug",
    inviteCode: "ABC123",
  };
  const request = (overrides = {}) => ({
    url: () => "https://candidate.example/tournaments/fixture-slug?invite_code=ABC123&_rsc=flight-token",
    method: () => "GET",
    resourceType: () => "fetch",
    isNavigationRequest: () => false,
    frame: () => frame,
    headers: () => ({ rsc: "1" }),
    ...overrides,
  });
  const response = (requestValue, overrides = {}) => ({
    request: () => requestValue,
    status: () => 200,
    finished: async () => null,
    ...overrides,
  });
  const active = new Set();
  const timers = {
    setTimeout(callback, ms) {
      assert.equal(ms, 15_000);
      active.add(callback);
      return callback;
    },
    clearTimeout(callback) { active.delete(callback); },
  };
  const onlyTimer = () => {
    assert.equal(active.size, 1);
    return [...active][0];
  };
  const events = ["request", "response", "requestfailed"];
  const listeners = () => events.map((event) => page.listenerCount(event));
  const initial = listeners();
  const begin = () => {
    const waiter = Reporter.waitForCandidateInviteFlight(page, expected, undefined, timers);
    assert.deepEqual(listeners(), initial.map((count) => count + 1));
    return waiter;
  };
  const assertOutcome = async (waiter, outcome) => {
    // Let the finished() continuation settle. An unresolved promise must fail
    // this fixture even when the fake clock has no Node handles left.
    await Promise.resolve();
    assert.equal(await Promise.race([waiter.promise, Promise.resolve("unsettled")]), outcome);
    assert.deepEqual(listeners(), initial);
    assert.equal(active.size, 0);
    assert.equal(waiter.cancel(), outcome);
  };

  const delayed = begin();
  const headersDeadline = onlyTimer();
  for (const unrelated of [
    request({ headers: () => ({ rsc: "1", "next-router-prefetch": "1" }) }),
    request({ headers: () => ({ rsc: "1", "next-router-segment-prefetch": "1" }) }),
    request({ headers: () => ({}) }),
    request({ frame: () => ({}) }),
    request({ method: () => "POST" }),
    request({ url: () => "https://candidate.example/tournaments/fixture-slug?invite_code=OTHER" }),
  ]) {
    page.emit("request", unrelated);
    page.emit("response", response(unrelated));
    page.emit("requestfailed", unrelated);
  }
  const first = request();
  const duplicate = request();
  page.emit("request", first);
  page.emit("request", duplicate);
  page.emit("response", response(duplicate));
  page.emit("requestfailed", duplicate);
  assert.equal(onlyTimer(), headersDeadline);
  const completion = Promise.withResolvers();
  page.emit("response", response(first, { finished: () => completion.promise }));
  const finishDeadline = onlyTimer();
  assert.notEqual(finishDeadline, headersDeadline);
  page.emit("response", response(first, { status: () => 503 }));
  page.emit("requestfailed", duplicate);
  await Promise.resolve();
  assert.equal(onlyTimer(), finishDeadline);
  completion.resolve(null);
  await assertOutcome(delayed, "completed");

  const before = begin();
  page.emit("request", first);
  page.emit("requestfailed", first);
  page.emit("response", response(duplicate));
  await assertOutcome(before, "request_failed_before_headers");

  const after = begin();
  const lateSuccess = Promise.withResolvers();
  page.emit("request", first);
  page.emit("response", response(first, { finished: () => lateSuccess.promise }));
  page.emit("request", duplicate);
  page.emit("response", response(duplicate));
  page.emit("requestfailed", first);
  lateSuccess.resolve(null);
  await assertOutcome(after, "request_failed_after_headers");

  for (const [outcome, overrides] of [
    ["http_non_200", { status: () => 503 }],
    ["finish_non_null", { finished: async () => new Error("PRIVATE_WORKFLOW_MARKER") }],
    ["finish_non_null", { finished: async () => undefined }],
    ["finish_rejected", { finished: async () => { throw new Error("PRIVATE_WORKFLOW_MARKER"); } }],
    ["finish_timeout", { finished: () => new Promise(() => undefined) }],
  ]) {
    const waiter = begin();
    page.emit("request", first);
    page.emit("response", response(first, overrides));
    if (outcome === "finish_timeout") onlyTimer()();
    await assertOutcome(waiter, outcome);
  }

  const timeout = begin();
  page.emit("request", first);
  onlyTimer()();
  await assertOutcome(timeout, "headers_timeout");

  const cancelled = begin();
  const lateFailure = Promise.withResolvers();
  page.emit("request", first);
  page.emit("response", response(first, { finished: () => lateFailure.promise }));
  cancelled.cancel();
  page.emit("response", response(first));
  page.emit("requestfailed", first);
  lateFailure.reject(new Error("PRIVATE_WORKFLOW_MARKER"));
  await assertOutcome(cancelled, "cancelled");
}

Promise.all([
  candidateContextRscDrainHelperContract(),
  lifecycleCleanupHelperContract(),
  candidateInviteFlightWaiterContract(),
  lateRscArrivalDuringBrowserFlushContract(),
  strictRscDrainEventContracts(),
]).then(() => {
  process.stdout.write("candidate-qa-reporter-contract: PASS\n");
}).catch((error) => {
  process.stderr.write(`${error?.stack ?? error}\n`);
  process.exitCode = 1;
});
