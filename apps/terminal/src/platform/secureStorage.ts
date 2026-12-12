export interface SecureStorage {getToken():Promise<string|null>;setToken(value:string):Promise<void>;clear():Promise<void>}
// Per-instance volatile storage; no browser persistence or URL transport.
export class MemorySecureStorage implements SecureStorage {
  #token:string|null=null;
  async getToken(){return this.#token}
  async setToken(value:string){if(!/^[A-Za-z0-9_-]{43}$/.test(value))throw Error('INVALID_TOKEN_FORMAT');this.#token=value}
  async clear(){this.#token=null}
}