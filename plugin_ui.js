import{forwardRef as b,createElement as U}from"react";var f=(...a)=>a.filter((e,t,u)=>!!e&&e.trim()!==""&&u.indexOf(e)===t).join(" ").trim();var p=a=>a.replace(/([a-z0-9])([A-Z])/g,"$1-$2").toLowerCase();var L=a=>a.replace(/^([A-Z])|[\s-_]+(\w)/g,(e,t,u)=>u?u.toUpperCase():t.toLowerCase());var i=a=>{let e=L(a);return e.charAt(0).toUpperCase()+e.slice(1)};import{forwardRef as y,createElement as x}from"react";var s={xmlns:"http://www.w3.org/2000/svg",width:24,height:24,viewBox:"0 0 24 24",fill:"none",stroke:"currentColor",strokeWidth:2,strokeLinecap:"round",strokeLinejoin:"round"};var m=a=>{for(let e in a)if(e.startsWith("aria-")||e==="role"||e==="title")return!0;return!1};import{createContext as R,useContext as T,useMemo as Q,createElement as J}from"react";var q=R({});var I=()=>T(q);var C=y(({color:a,size:e,strokeWidth:t,absoluteStrokeWidth:u,className:d="",children:o,iconNode:k,...c},P)=>{let{size:r=24,strokeWidth:n=2,absoluteStrokeWidth:w=!1,color:A="currentColor",className:B=""}=I()??{},M=u??w?Number(t??n)*24/Number(e??r):t??n;return x("svg",{ref:P,...s,width:e??r??s.width,height:e??r??s.height,stroke:a??A,strokeWidth:M,className:f("lucide",B,d),...!o&&!m(c)&&{"aria-hidden":"true"},...c},[...k.map(([D,F])=>x(D,F)),...Array.isArray(o)?o:[o]])});var S=(a,e)=>{let t=b(({className:u,...d},o)=>U(C,{ref:o,iconNode:e,className:f(`lucide-${p(i(a))}`,`lucide-${a}`,u),...d}));return t.displayName=i(a),t};var O=[["path",{d:"M16 10a2 2 0 0 1-2 2H6.828a2 2 0 0 0-1.414.586l-2.202 2.202A.71.71 0 0 1 2 14.286V4a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z",key:"1n2ejm"}],["path",{d:"M20 9a2 2 0 0 1 2 2v10.286a.71.71 0 0 1-1.212.502l-2.202-2.202A2 2 0 0 0 17.172 19H10a2 2 0 0 1-2-2v-1",key:"1qfcsi"}]],l=S("messages-square",O);import{render as H}from"@akashic/chat-ui-v1";import{jsx as G,jsxs as g}from"react/jsx-runtime";function h(a){if(a===null||typeof a!="object"||Array.isArray(a))return null;let e=a.sessions;if(!Array.isArray(e)||e.length===0)return null;let t=[];for(let u of e){if(u===null||typeof u!="object")return null;let{session_id:d,title:o}=u;if(typeof d!="string"||!d||typeof o!="string")return null;t.push({sessionId:d,title:o})}return t}var v={slots:{"message.part":{accepts:a=>a.kind==="session.reference"&&h(a.value)!==null,mount(a,e){let t=h(e.block.value);return t?H(a,g("div",{className:"message-session-reference","aria-label":"\u5F15\u7528\u4E86\u4F1A\u8BDD",children:[G(l,{size:15,"aria-hidden":"true"}),g("span",{children:["\u5F15\u7528 ",t.length," \u4E2A\u4F1A\u8BDD\uFF1A",t.map(u=>u.title||u.sessionId).join("\u3001")]})]})):void 0}}}},Ca=v;export{Ca as default};
/*! Bundled license information:

lucide-react/dist/esm/shared/src/utils/mergeClasses.mjs:
lucide-react/dist/esm/shared/src/utils/toKebabCase.mjs:
lucide-react/dist/esm/shared/src/utils/toCamelCase.mjs:
lucide-react/dist/esm/shared/src/utils/toPascalCase.mjs:
lucide-react/dist/esm/defaultAttributes.mjs:
lucide-react/dist/esm/shared/src/utils/hasA11yProp.mjs:
lucide-react/dist/esm/context.mjs:
lucide-react/dist/esm/Icon.mjs:
lucide-react/dist/esm/createLucideIcon.mjs:
lucide-react/dist/esm/icons/messages-square.mjs:
lucide-react/dist/esm/lucide-react.mjs:
  (**
   * @license lucide-react v1.28.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)
*/
