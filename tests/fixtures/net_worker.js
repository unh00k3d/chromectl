onmessage = () => {
  fetch('/data.json?from=worker')
    .then(r => r.text())
    .then(t => postMessage(t.length));
};
