// Talks to the local server.

async function call(method, path, body, raw = false) {
  const options = { method };
  if (body !== undefined) options.body = raw ? body : JSON.stringify(body);
  else if (method === "POST") options.body = "{}";
  const answer = await fetch(`/api/${path}`, options);
  const item = await answer.json();
  if (!answer.ok) throw new Error(item.error);
  return item;
}

export const get = (path) => call("GET", path);
export const post = (path, body) => call("POST", path, body);
export const remove = (path) => call("DELETE", path);
export const upload = (path, file) => call("POST", path, file, true);

/** Calls `onMessage` for everything that happens in the lab, in order. */
export function listen(onMessage, onState) {
  const source = new EventSource("/api/stream");
  source.onopen = () => onState(true);
  source.onerror = () => onState(false);
  source.onmessage = (event) => {
    for (const message of JSON.parse(event.data)) onMessage(message);
  };
}
