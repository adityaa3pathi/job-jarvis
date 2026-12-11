// Run inside the LinkedIn tab only when the owner clicks a button in the popup. These read
// the page or fill LinkedIn's own boxes; they never press Send, connect, like or post.
function jjWait(find, ms = 6000) {
  return new Promise((resolve) => {
    const start = Date.now();
    const tick = () => {
      const found = find();
      if (found || Date.now() - start > ms) return resolve(found || null);
      setTimeout(tick, 150);
    };
    tick();
  });
}

function jjText(el) {
  return (el?.innerText || el?.textContent || "").replace(/\s+/g, " ").trim();
}

function jjReadProfile() {
  const top = document.querySelector("main section") || document.querySelector("main");
  const name = jjText(top?.querySelector("h1"));
  const headline = jjText(top?.querySelector(".text-body-medium"));
  return { name, title: headline.slice(0, 160), url: location.href.split("?")[0] };
}

function jjReadJob() {
  const pick = (sels) => sels.map((s) => document.querySelector(s)).find((el) => el && jjText(el));
  const title = jjText(pick([".job-details-jobs-unified-top-card__job-title", ".jobs-unified-top-card__job-title", "main h1"]));
  const company = jjText(
    pick([".job-details-jobs-unified-top-card__company-name a", ".job-details-jobs-unified-top-card__company-name", ".jobs-unified-top-card__company-name", "main a[href*='/company/']"]),
  );
  const place = jjText(pick([".job-details-jobs-unified-top-card__primary-description-container", ".job-details-jobs-unified-top-card__tertiary-description-container", ".jobs-unified-top-card__bullet"]));
  const description = jjText(pick(["#job-details", ".jobs-description__content", ".jobs-box__html-content"]));
  return { url: location.href, title, company, location: place.split("·")[0].trim(), description: description.slice(0, 50000) };
}

function jjOnceSent(outreachId, isSend) {
  let done = false;
  const handler = (event) => {
    if (done || !isSend(event)) return;
    done = true;
    document.removeEventListener("click", handler, true);
    document.removeEventListener("keydown", handler, true);
    chrome.runtime.sendMessage({ type: "sent", outreachId });
  };
  document.addEventListener("click", handler, true);
  document.addEventListener("keydown", handler, true);
}

async function jjFillInvite(text, outreachId) {
  const top = document.querySelector("main section") || document.querySelector("main");
  const buttons = () => [...document.querySelectorAll("main button, div[role='menu'] [role='button'], .artdeco-dropdown__content [role='button']")];
  if (buttons().some((b) => /^Pending\b/i.test(jjText(b)) || /withdraw invitation/i.test(b.getAttribute("aria-label") || ""))) {
    return "An invite is already pending for this person.";
  }
  let connect = buttons().find((b) => /^Invite .* to connect$/i.test(b.getAttribute("aria-label") || ""));
  if (!connect) {
    const more = top?.querySelector("button[aria-label='More actions'], button[aria-label='More']");
    more?.click();
    connect = await jjWait(() => buttons().find((b) => /to connect$/i.test(b.getAttribute("aria-label") || "") || jjText(b) === "Connect"));
  }
  if (!connect) return "No Connect button found. You may already be connected; use Fill message instead.";
  connect.click();
  const addNote = await jjWait(() => document.querySelector("div[role='dialog'] button[aria-label='Add a note']"));
  if (!addNote) return "LinkedIn's invite box did not open as expected. Add the note by hand.";
  addNote.click();
  const box = await jjWait(() => document.querySelector("div[role='dialog'] textarea[name='message'], textarea#custom-message"));
  if (!box) return "No note box found. Paste the note by hand.";
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set;
  setter.call(box, text);
  box.dispatchEvent(new Event("input", { bubbles: true }));
  box.focus();
  jjOnceSent(outreachId, (e) => {
    const btn = e.type === "click" && e.target.closest?.("div[role='dialog'] button");
    return !!btn && /send/i.test((btn.getAttribute("aria-label") || "") + jjText(btn));
  });
  return "Note filled in. Check it, then press Send in LinkedIn.";
}

async function jjFillMessage(text, outreachId) {
  const top = document.querySelector("main section") || document.querySelector("main");
  const message = [...(top?.querySelectorAll("button, a") || [])].find((b) => /^Message\b/i.test((b.getAttribute("aria-label") || "") + " " + jjText(b)) || jjText(b) === "Message");
  if (!message) return "No Message button found. They may not have accepted yet.";
  message.click();
  const box = await jjWait(() => [...document.querySelectorAll(".msg-form__contenteditable[contenteditable='true']")].pop());
  if (!box) return "LinkedIn's message box did not open. Paste the message by hand.";
  box.focus();
  document.execCommand("selectAll", false);
  document.execCommand("insertText", false, text);
  jjOnceSent(outreachId, (e) => {
    if (e.type === "keydown") return e.key === "Enter" && !e.shiftKey && !!e.target.closest?.(".msg-form");
    const btn = e.target.closest?.("button.msg-form__send-button, .msg-form button[type='submit']");
    return !!btn;
  });
  return "Message filled in. Check it, then press Send in LinkedIn.";
}

// --- Collect hiring posts: reads the feed posts already loaded on the page, on the owner's click.
// It never scrolls, expands, opens comments or messages, or presses anything on LinkedIn.
// `var`, not `const`: the popup injects this file again for each click.
var JJ_POST_URN = /urn:li:(?:activity|share|ugcPost):\d{6,25}/;
var JJ_MAX_POSTS = 60; // the server's limit for one click
globalThis.jjSentPosts = globalThis.jjSentPosts || new Set(); // urns already collected on this page

function jjPostUrn(node) {
  for (const value of [node.getAttribute("data-urn"), node.getAttribute("data-id")]) {
    const found = (value || "").match(JJ_POST_URN);
    if (found) return found[0];
  }
  const link = node.querySelector("a[href*='/feed/update/urn:li:']");
  const found = (link?.getAttribute("href") || "").match(JJ_POST_URN);
  return found ? found[0] : "";
}

function jjPostNodes(root = document) {
  const nodes = [...root.querySelectorAll("[data-urn*='urn:li:activity:'], [data-urn*='urn:li:ugcPost:'], [data-urn*='urn:li:share:'], [data-id*='urn:li:activity:']")];
  // A wrapper can carry the post's urn and a repost holds the original's: keep the outermost.
  return nodes.filter((n) => !nodes.some((other) => other !== n && other.contains(n)));
}

var JJ_POST_TEXT = ".update-components-text, .feed-shared-update-v2__description, .feed-shared-text";
var JJ_COMMENTS = "[class*='comments-'], .social-details-social-activity";

function jjPostText(post) {
  const inComments = (el) => {
    const box = el.closest(JJ_COMMENTS);
    return !!box && post.contains(box);
  };
  const all = [...post.querySelectorAll(JJ_POST_TEXT)].filter((el) => !inComments(el));
  const blocks = all.filter((el) => !all.some((other) => other !== el && other.contains(el)));
  const texts = [];
  for (const el of blocks) {
    const text = (el.innerText || el.textContent || "")
      .replace(/\bhashtag#/g, "#")
      .replace(/…\s*(?:see )?more\s*$/i, "")
      .replace(/[ \t]+/g, " ")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
    if (text && !texts.includes(text)) texts.push(text);
  }
  return texts.join("\n\n").slice(0, 20000);
}

function jjPostAuthor(post) {
  const actor = post.querySelector(".update-components-actor, .feed-shared-actor") || post;
  const nameEl = actor.querySelector(".update-components-actor__title span[aria-hidden='true'], .update-components-actor__name span[aria-hidden='true'], .feed-shared-actor__name span[aria-hidden='true']")
    || actor.querySelector(".update-components-actor__title, .update-components-actor__name, .feed-shared-actor__name");
  const link = [...actor.querySelectorAll("a[href*='/in/']")].map((a) => a.getAttribute("href") || "").find(Boolean) || "";
  const ageEl = actor.querySelector(".update-components-actor__sub-description span[aria-hidden='true'], .update-components-actor__sub-description, .feed-shared-actor__sub-description");
  return {
    author: jjText(nameEl).slice(0, 200),
    author_url: link.startsWith("http") ? link.split("?")[0].slice(0, 300) : link ? `https://www.linkedin.com${link.split("?")[0]}`.slice(0, 300) : "",
    age: jjText(ageEl).split("•")[0].trim().slice(0, 60),
  };
}

function jjReadFeedPosts() {
  const posts = [];
  let found = 0;
  for (const node of jjPostNodes()) {
    const urn = jjPostUrn(node);
    if (!urn) continue;
    found += 1;
    if (globalThis.jjSentPosts.has(urn) || posts.some((p) => p.urn === urn)) continue;
    const text = jjPostText(node);
    if (!text) continue; // a photo or video with no words
    posts.push({ urn, text, ...jjPostAuthor(node) });
    if (posts.length >= JJ_MAX_POSTS) break;
  }
  return { found, posts };
}

function jjMarkPostsSent(urns) {
  for (const urn of urns) globalThis.jjSentPosts.add(urn);
  return globalThis.jjSentPosts.size;
}
