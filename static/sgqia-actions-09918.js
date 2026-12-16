/* Only reveals already-authorized form sections. Never submits or changes a record. */
(function(){'use strict';
 const ids=new Set(['document-metadata','descartar-documento','cancelar-documento','archive-model','account-toggle','account-delete','equipment-disposition','retire-control']);
 function reveal(){const id=location.hash.slice(1);if(!ids.has(id))return;const target=document.getElementById(id);if(!target)return;for(let n=target;n;n=n.parentElement){if(n.tagName==='DETAILS')n.open=true;}target.classList.add('sgq-action-target');requestAnimationFrame(()=>target.scrollIntoView({block:'start'}));}
 if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',reveal);else reveal();window.addEventListener('hashchange',reveal);
})();
