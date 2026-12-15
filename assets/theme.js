(() => {
  'use strict';
  const key='paper-trading-theme-v1';let theme='dark';
  try{const saved=localStorage.getItem(key);if(saved==='light'||saved==='dark')theme=saved;}catch(e){}
  function apply(value,persist=false){
    theme=value==='light'?'light':'dark';document.documentElement.dataset.theme=theme;
    const button=document.getElementById('theme-toggle');
    if(button){button.textContent=theme==='dark'?'☀ 浅色主题':'☾ 深色主题';button.setAttribute('aria-label',theme==='dark'?'切换到浅色主题':'切换到深色主题');button.setAttribute('aria-pressed',String(theme==='dark'));}
    if(persist)try{localStorage.setItem(key,theme);}catch(e){}
  }
  apply(theme);
  document.addEventListener('DOMContentLoaded',()=>{apply(theme);document.getElementById('theme-toggle')?.addEventListener('click',()=>apply(theme==='dark'?'light':'dark',true));});
  window.addEventListener('storage',event=>{if(event.key===key)apply(event.newValue);});
})();
