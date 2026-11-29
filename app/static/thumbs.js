// 缩略图加载器：
// - 端点在后台缩图时返回 202，前端按 Retry-After 轮询，不阻塞页面其它操作
// - 生成失败返回 503：展示“预览不可用”，原图链接始终保留可点开
// - 成功后把缩略图字节交给 <img>；整页轮询换帧时会重建节点，自然换成新图
(function () {
  const RETRY_MS = 1000;
  const FAIL_RETRY_MS = 5000;

  async function loadThumb(img) {
    if (img.dataset.thumbState === 'loading') return;
    img.dataset.thumbState = 'loading';
    const url = img.dataset.thumb;
    try {
      const resp = await fetch(url, { headers: { 'Accept': 'application/json, image/png' } });
      if (resp.status === 202) {
        img.dataset.thumbState = '';
        setTimeout(() => loadThumb(img), RETRY_MS);
        return;
      }
      if (resp.status === 503) {
        showUnavailable(img);
        // 失败不是永久的（缓存可淘汰/重启后重试），稍后再试一次
        img.dataset.thumbState = '';
        setTimeout(() => loadThumb(img), FAIL_RETRY_MS);
        return;
      }
      if (!resp.ok) {
        showUnavailable(img);
        return;
      }
      const blob = await resp.blob();
      const oldUrl = img.dataset.objectUrl;
      img.src = URL.createObjectURL(blob);
      if (oldUrl) URL.revokeObjectURL(oldUrl);
      img.dataset.objectUrl = img.src;
      const box = img.closest('.thumb-box');
      if (box) box.classList.remove('thumb-unavailable');
      img.classList.add('thumb-ready');
      img.dataset.thumbState = 'ready';
    } catch (_) {
      // 网络抖动：稍后重试
      img.dataset.thumbState = '';
      setTimeout(() => loadThumb(img), RETRY_MS);
    }
  }

  function showUnavailable(img) {
    const box = img.closest('.thumb-box');
    if (box) box.classList.add('thumb-unavailable');
    img.alt = '预览不可用，点此打开原图';
  }

  function scan(root) {
    root.querySelectorAll('img.thumb[data-thumb]:not([data-thumb-state])')
      .forEach((img) => {
        img.dataset.thumbState = '';
        loadThumb(img);
      });
  }

  document.addEventListener('DOMContentLoaded', () => scan(document));
  window.reloadThumbnails = () => scan(document);
})();
