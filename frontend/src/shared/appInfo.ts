import pkg from '../../package.json';

export const APP_VERSION: string = pkg.version;
export const BUILD_MODE: string = import.meta.env.MODE;
