import {episodeId} from '../contracts';
export interface PushClient {episodeFromUrl(url:string):string|null;permissionStatus():string;subscribeLinks(handler:(episode:string)=>void):()=>void}
export class WebPushClient implements PushClient {
 episodeFromUrl(url:string){try{return episodeId(new URL(url).searchParams.get('episode'))}catch{return null}}
 permissionStatus(){return typeof Notification==='undefined'?'UNSUPPORTED':Notification.permission}
 subscribeLinks(handler:(episode:string)=>void){const listener=()=>{const id=this.episodeFromUrl(location.href);if(id)handler(id)};window.addEventListener('popstate',listener);return()=>window.removeEventListener('popstate',listener)}
}