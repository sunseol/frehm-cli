"use strict";

const el = id => document.getElementById(id);
const form = document.querySelector("form");
const storageKey = "frehm.first-edit.v1";
const limit = 300000;
let state = {};
let timer;

function elapsed(ms) {
  const seconds = Math.ceil(ms / 1000);
  return [Math.floor(seconds / 60), seconds % 60].map(x => String(x).padStart(2, "0")).join(":");
}

function show() {
  clearInterval(timer);
  const active = state.begin != null && state.end == null;
  el("trial").hidden = state.end != null;
  el("intro").hidden = state.begin != null;
  el("running").hidden = !active;
  el("review").hidden = state.end == null || !!state.answers;
  el("result").hidden = !state.answers;
  if (active) {
    const installed = state.installed != null;
    el("stage").textContent = installed ? "첫 편집 진행 중" : "설치 진행 중";
    el("now").textContent = installed
      ? "내 영상에 자막을 넣고 저장한 MP4를 열어 확인한 뒤 아래 버튼을 누르세요."
      : "설치가 끝나면 바로 아래 버튼을 누르세요. 공식 안내는 새 탭에서 계속 볼 수 있습니다.";
    el("advance").textContent = installed ? "결과 영상 확인 완료" : "설치 완료";
    el("missed").hidden = installed;
    const tick = () => { el("elapsed").textContent = elapsed(Math.max(0, Date.now() - state.begin)); };
    tick();
    timer = setInterval(tick, 500);
    el("stage").focus();
  } else if (state.end != null) {
    el("elapsedLabel").textContent = (state.done ? "완료" : "중단") + " · " + elapsed(state.end - state.begin);
    form.elements.verified.disabled = !state.done;
    el("confirmation").hidden = !state.done;
    if (state.answers) {
      for (const [name, value] of Object.entries(state.answers)) form.elements[name].value = value;
      report();
      el("outcome").focus();
    } else {
      el("reviewTitle").focus();
    }
  }
}

function save() {
  try { sessionStorage.setItem(storageKey, JSON.stringify(state)); } catch { /* Private mode can block storage. */ }
  show();
}

function report() {
  const total = state.end - state.begin;
  const duration = state.installed == null ? null : state.end - state.installed;
  const a = state.answers;
  const status = !state.done ? "중단" : a.verified !== "내 영상과 자막 확인" ? "결과 미확인"
    : a.first !== "처음 설치하고 사용" ? "기존 사용자" : a.help !== "도움 없이 진행" ? "외부 도움 사용"
    : total > limit ? "5분 초과" : "5분 이내 완료";
  el("outcome").textContent = status;
  el("reason").textContent = "총 " + elapsed(total) + " · 공식 안내를 연 시점부터 측정한 자기 보고 기록입니다.";
  el("summary").value = [
    "Frehm · 첫 편집 시험 01 · " + status,
    a.os + " · " + a.first,
    a.help,
    "전체 " + elapsed(total),
    "설치 " + (duration == null ? (state.done ? "시각 누락" : "미완료") : elapsed(state.installed - state.begin)),
    "설치 후 편집 " + (duration == null ? "미측정" : elapsed(duration) + (state.done ? "" : " 후 중단")),
    state.done ? a.verified : (duration == null ? "설치 중 중단" : "편집 중 중단"),
    "가장 막힌 단계 · " + a.friction
  ].join("\n");
  el("notice").textContent = "";
}

function finish(done) {
  state.end = Math.max(Date.now(), state.installed ?? state.begin);
  state.done = done;
  save();
}

el("begin").onclick = () => { state = { begin: Date.now() }; save(); };
el("advance").onclick = () => {
  if (state.installed != null) return finish(true);
  state.installed = Math.max(Date.now(), state.begin);
  save();
};
el("stop").onclick = () => finish(false);
el("missed").onclick = () => finish(true);
form.onsubmit = event => {
  event.preventDefault();
  state.answers = Object.fromEntries(new FormData(form));
  save();
};
el("back").onclick = () => { delete state.answers; save(); };
el("copy").onclick = async () => {
  try {
    await navigator.clipboard.writeText(el("summary").value);
    el("notice").textContent = "기록을 복사했습니다.";
  } catch {
    el("summary").select();
    el("notice").textContent = "선택한 기록을 직접 복사해 주세요.";
  }
};
el("reset").onclick = () => {
  if (!confirm("이 탭에 보관된 시간과 응답을 지울까요?")) return;
  state = {};
  form.reset();
  el("summary").value = "";
  el("notice").textContent = "";
  try { sessionStorage.removeItem(storageKey); } catch {}
  show();
  el("begin").focus();
};
try { state = JSON.parse(sessionStorage.getItem(storageKey)) || {}; } catch {}
show();
