"use strict";

const messages = {
  not_started: ["No saved job", "Check the repository, advisory ID, and worker state directory."],
  preparing: ["Preparing patch", "The worker last recorded a patch preparation step."],
  publishing: ["Publishing draft", "The worker last recorded a draft publication step."],
  proposal_ready: ["Proposal ready", "The worker prepared changes for review."],
  pull_request_opened: ["Draft pull request recorded", "Review the patch in the temporary private fork."],
  needs_review: ["Needs review", "Check the worker output for the reason it stopped."],
  retryable_error: ["Worker error", "Check the worker output before retrying the job."],
};

const form = document.querySelector("#job-form");
const button = document.querySelector("#lookup");
const identity = document.querySelector("#identity");
const title = document.querySelector("#status-value");
const detail = document.querySelector("#status-detail");
const pullRequest = document.querySelector("#pull-request");

function show(heading, description) {
  title.textContent = heading;
  detail.textContent = description;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (button.getAttribute("aria-disabled") === "true") return;

  const repo = document.querySelector("#repo").value.trim();
  const ghsa = document.querySelector("#ghsa").value.trim().toLowerCase().replace(/^ghsa-/, "GHSA-");
  const params = new URLSearchParams({ repo, ghsa });
  const repoText = document.createElement("span");
  repoText.textContent = repo;
  identity.replaceChildren(repoText, ghsa);
  identity.hidden = false;
  pullRequest.hidden = true;
  pullRequest.removeAttribute("href");
  button.setAttribute("aria-disabled", "true");
  button.textContent = "Checking status";
  show("Checking status", "Reading the local job state.");

  try {
    const response = await fetch(`/api/job?${params}`, { cache: "no-store" });
    if (response.status === 400) {
      show("Check the job details", "Enter a repository as owner/name and an advisory ID as GHSA-xxxx-xxxx-xxxx.");
      return;
    }
    if (!response.ok) throw new Error("Status unavailable");
    const result = await response.json();
    if (!Object.hasOwn(messages, result.status)) throw new Error("Unrecognized status");
    const [heading, description] = messages[result.status];
    show(heading, result.step || description);
    if (result.status === "pull_request_opened" && result.url) {
      pullRequest.href = result.url;
      pullRequest.hidden = false;
    }
  } catch {
    show("Status unavailable", "Check that the dashboard can read the worker state directory, then try again.");
  } finally {
    button.removeAttribute("aria-disabled");
    button.textContent = "Check status";
  }
});

button.disabled = false;
