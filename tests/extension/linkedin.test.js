// @vitest-environment jsdom
// The "Collect hiring posts" reader. Every sample is made up: no real person's post or name.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { beforeAll, beforeEach, describe, expect, it } from "vitest";

const HERE = dirname(fileURLToPath(import.meta.url));
const SOURCE = readFileSync(join(HERE, "../../extension/linkedin.js"), "utf8");

beforeAll(() => {
  (0, eval)(SOURCE); // as chrome.scripting injects it: top-level names become globals
});

beforeEach(() => {
  document.body.innerHTML = "";
  globalThis.jjSentPosts.clear();
});

const actor = (name, slug, age) => `
  <div class="update-components-actor">
    <a class="update-components-actor__meta-link" href="/in/${slug}/?miniProfileUrn=x">
      <span class="update-components-actor__title"><span aria-hidden="true">${name}</span><span class="visually-hidden">${name}</span></span>
    </a>
    <span class="update-components-actor__sub-description"><span aria-hidden="true">${age} • Edited • </span></span>
  </div>`;

const FEED = `
  <main>
    <div data-id="urn:li:activity:7270000000000000001">
      <div class="feed-shared-update-v2" data-urn="urn:li:activity:7270000000000000001">
        ${actor("Kavya Iyer", "kavya-iyer", "2d")}
        <div class="feed-shared-inline-show-more-text">
          <span class="update-components-text">We're hiring!<br>AI Engineer at Orbit, Pune. <a><span>hashtag#hiring</span></a></span>
          <button>…see more</button>
        </div>
        <div class="comments-comments-list">
          <span class="update-components-text">Interested! Please check my DM</span>
        </div>
      </div>
    </div>
    <div class="feed-shared-update-v2" data-urn="urn:li:activity:7270000000000000002">
      ${actor("Arjun Mehta", "arjun-m", "5h")}
      <span class="update-components-text">Great role, sharing for reach</span>
      <div class="update-components-mini-update-v2" data-urn="urn:li:activity:7260000000000000009">
        <span class="update-components-text">Hiring a backend developer (Node.js), remote India</span>
      </div>
    </div>
    <div class="feed-shared-update-v2" data-urn="urn:li:activity:7270000000000000003">
      ${actor("Neel Shah", "neel-shah", "1w")}
      <img alt="photo only">
    </div>
  </main>`;

describe("jjReadFeedPosts", () => {
  it("reads each loaded post once, with its author and age, and leaves comments out", () => {
    document.body.innerHTML = FEED;
    const { found, posts } = globalThis.jjReadFeedPosts();
    expect(found).toBe(3);
    expect(posts.map((p) => p.urn)).toEqual(["urn:li:activity:7270000000000000001", "urn:li:activity:7270000000000000002"]);
    const [first, repost] = posts;
    expect(first.text).toContain("AI Engineer at Orbit, Pune.");
    expect(first.text).toContain("#hiring");
    expect(first.text).not.toContain("hashtag#");
    expect(first.text).not.toContain("Interested");
    expect(first).toMatchObject({ author: "Kavya Iyer", author_url: "https://www.linkedin.com/in/kavya-iyer/", age: "2d" });
    // A repost carries its own words and the original's, as one post.
    expect(repost.text).toBe("Great role, sharing for reach\n\nHiring a backend developer (Node.js), remote India");
    expect(repost.age).toBe("5h");
  });

  it("skips posts already collected on this page, so the next click sends only new ones", () => {
    document.body.innerHTML = FEED;
    globalThis.jjMarkPostsSent(["urn:li:activity:7270000000000000001"]);
    const { found, posts } = globalThis.jjReadFeedPosts();
    expect(found).toBe(3);
    expect(posts.map((p) => p.urn)).toEqual(["urn:li:activity:7270000000000000002"]);
  });

  it("finds a post marked only on its wrapper", () => {
    document.body.innerHTML = `<div data-id="urn:li:activity:7270000000000000005"><span class="update-components-text">Hiring</span></div>`;
    expect(globalThis.jjReadFeedPosts().posts[0].urn).toBe("urn:li:activity:7270000000000000005");
  });

  it("finds nothing on a page with no posts", () => {
    document.body.innerHTML = "<main><h1>Jobs</h1></main>";
    expect(globalThis.jjReadFeedPosts()).toEqual({ found: 0, posts: [] });
  });

  it("can be injected again without errors", () => {
    expect(() => (0, eval)(SOURCE)).not.toThrow();
  });
});
